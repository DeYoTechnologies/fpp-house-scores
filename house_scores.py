#!/usr/bin/env python3
"""House Scores daemon - runs forever on the FPP box (started by scripts/postStart.sh after fppd starts).

Config : /home/fpp/media/config/house-scores.json  (copied from config.default.json on first run;
         edit it from the plugin's status page in the FPP UI)
Status : /home/fpp/media/config/house-scores-status.json  (shown on the status page)
Log    : /home/fpp/media/logs/house-scores.log
Records: /home/fpp/media/logs/house-scores-games/*.jsonl  (every ESPN snapshot, for replaying games later)
"""
import fcntl, json, os, shutil, sys, time, traceback
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import score_engine as se
from fpp_output import FppOutput
from director import Director
import threading

MEDIA = os.environ.get("FPP_MEDIA", "/home/fpp/media")
CFG = os.path.join(MEDIA, "config", "house-scores.json")
STATUS = os.path.join(MEDIA, "config", "house-scores-status.json")
RECORDS = os.path.join(MEDIA, "logs", "house-scores-games")


LOGFILE = os.path.join(MEDIA, "logs", "house-scores.log")


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:                                   # write the log ourselves (no shell redirect to go wrong)
        with open(LOGFILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def in_quiet_window(cfg, now=None):
    """config "quiet_windows": [["2026-12-31 23:24", "2027-01-01 00:06"], ...] (local time). Inside one, everything
    sports is off exactly like the status page switch; it comes back by itself when the window ends."""
    now = now or datetime.now()
    for w in cfg.get("quiet_windows", []):
        try:
            a, b = (datetime.strptime(x, "%Y-%m-%d %H:%M") for x in w)
        except (TypeError, ValueError):
            continue
        if a <= now < b:
            return True
    return False


RETIRED = {"iu_fb", "asu_fb"}              # past test teams: cleaned out of the saved settings


def load_cfg():
    """Defaults from the plugin, overridden by the user's file (so plugin updates can add new settings)."""
    with open(os.path.join(HERE, "config.default.json")) as f:
        cfg = json.load(f)
    if not os.path.exists(CFG):
        os.makedirs(os.path.dirname(CFG), exist_ok=True)
        shutil.copy(os.path.join(HERE, "config.default.json"), CFG)
    with open(CFG) as f:
        user = json.load(f)
    if user.get("teams") and all(isinstance(x, str) for x in user["teams"]):
        # old settings format (a list of keys) -> the full team list, so new teams/leagues show up and can be edited
        user["teams"] = cfg["teams"]
        with open(CFG, "w") as f:
            json.dump(user, f, indent=2)
    # temporary teams (e.g. a takeover test game) come and go with plugin updates: add new ones to the saved
    # settings, and take out ones the plugin no longer offers
    offered = {t["key"] for t in cfg["teams"] if t.get("auto_add")}
    teams = [t for t in user.get("teams", []) if isinstance(t, dict)]
    have = {t.get("key") for t in teams}
    current = {t["key"]: t for t in cfg["teams"] if t.get("auto_add")}
    kept = [current.get(t.get("key"), t) if isinstance(t, dict) and t.get("auto_add") else t   # plugin-managed teams
            for t in user.get("teams", [])                                                   # follow the plugin
            if not (isinstance(t, dict) and t.get("auto_add") and t.get("key") not in offered)]
    added = [t for t in cfg["teams"] if t.get("auto_add") and t["key"] not in have] if user.get("teams") else []
    new_teams = kept + added if user.get("teams") else user.get("teams", [])
    # leftovers of a temporary team that is gone: its takeover switch and its celebrations in the saved settings
    gone = {t["key"] for t in teams if t.get("auto_add") and t.get("key") not in offered} | RETIRED
    off = [k for k in user.get("takeover_off", []) if k not in gone]
    ucel = {k: v for k, v in user.get("celebrations", {}).items() if not any(k.startswith(g + "_") for g in gone)}
    if new_teams != user.get("teams", []) or off != user.get("takeover_off", []) or ucel != user.get("celebrations", {}):
        if "teams" in user:
            user["teams"] = new_teams
        if "takeover_off" in user:
            user["takeover_off"] = off
        if "celebrations" in user:
            user["celebrations"] = ucel
        with open(CFG, "w") as f:
            json.dump(user, f, indent=2)
    cel = dict(cfg.get("celebrations", {}))
    for k, v in user.get("celebrations", {}).items():
        new = cel.get(k)
        if isinstance(v, str) and isinstance(new, dict) and new.get("seq") == v:
            continue                                     # an old saved copy of the same sequence, from before it had audio
        cel[k] = v
    cfg.update(user)
    cfg["celebrations"] = cel
    if in_quiet_window(cfg):
        cfg["scores_on"] = False                         # in memory only: the saved switch is not touched
    return cfg


_status_lock = threading.Lock()


def _write_json_atomic(path, data):
    """The status page file is written from two threads (the poll loop and the 5 s director refresh). They used
    to share one temp name: one thread's os.replace moved it away and the other's failed with FileNotFoundError,
    which crashed the service (Dec 21-22, three times - once 28 min before the ASU kickoff)."""
    with _status_lock:
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)


def write_status(games, any_live, cfg, director=None, teams=None):
    st = {"updated": datetime.now().isoformat(timespec="seconds"), "enabled": cfg.get("enabled", True),
          "live": any_live,
          "director": director.state() if director else None,
          "teams": [{"key": t["key"], "league": t["league"], "mode": t.get("mode", ""),
                     "takeover_on": t.get("mode") == "takeover" and t["key"] not in cfg.get("takeover_off", [])}
                    for t in (teams or [])],
          "games": [{"team": t["key"], "summary": g.summary(), "state": g.state, "start_utc": g.start}
                    for t, ev, g in games]}
    _write_json_atomic(STATUS, st)


def _other_copies():
    me, found = os.getpid(), []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == me:
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if any(a.endswith(b"house_scores.py") for a in args) and not any(a.startswith(b"--test") for a in args) \
                and any(b"python" in a for a in args[:1]):
            found.append(int(d))
    return found


def main():
    lock = open("/tmp/house-scores.lock", "a")
    for attempt in range(3):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one copy only
            break
        except OSError:
            # the newest copy wins: an older copy (e.g. from before a plugin update) is stopped so the
            # current code runs. Test runs (--test / --test-takeover) don't take the lock and are left alone.
            old = _other_copies()
            if not old or attempt == 2:
                log("already running")
                return
            log(f"stopping an older copy (pid {', '.join(map(str, old))}) so this version takes over")
            for pid in old:
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass
            time.sleep(5)
    cfg = load_cfg()
    log("House Scores starting")
    while not cfg.get("enabled", True):                       # paused from the status page
        write_status([], False, cfg)
        time.sleep(300)
        cfg = load_cfg()
    teams = se.teams_from_config(cfg, log)
    log("watching: " + ", ".join(f"{t['key']} ({t['league']}, {t.get('mode')})" for t in teams))
    out = FppOutput(cfg, log=log)
    out.setup()                     # find / add the overlay model that covers the whole window
    director = Director(out, cfg, log)
    if director.muted:
        log("ALL SCORES OFF (status page switch) - the show plays with no interruptions")
    threading.Thread(target=director.run, daemon=True).start()
    def refresh_status():                           # status page's Director panel, every 5 s
        while True:
            time.sleep(5)
            try:
                c = load_cfg()                              # status page switches
                director.set_muted(not c.get("scores_on", True))
                director.set_takeover_off(c.get("takeover_off", []))
                with _status_lock:
                    with open(STATUS) as f:
                        st = json.load(f)
                st["director"] = director.state()
                _write_json_atomic(STATUS, st)
            except Exception:
                pass
    threading.Thread(target=refresh_status, daemon=True).start()
    threading.Thread(target=watch_test_requests, args=(director,), daemon=True).start()
    threading.Thread(target=watch_loop, args=(director, teams), daemon=True).start()
    def status_cb(games, live):
        try:
            write_status(games, live, load_cfg(), director, teams)
        except Exception as e:                          # the status page is cosmetic: never stop the show for it
            log(f"status page not written: {e!r}")
    se.run_live(out, record_dir=RECORDS, teams=teams, log=log, director=director, status_cb=status_cb)


def _fake_event(abbr, tid, us, them, state="in", detail="1:42 - 4th"):
    name = {"in": "STATUS_IN_PROGRESS", "post": "STATUS_FINAL"}[state]
    return {"id": "test", "date": "", "status": {"period": 4, "displayClock": "1:42",
            "type": {"state": state, "name": name, "shortDetail": detail, "completed": state == "post"}},
            "competitions": [{"competitors": [
                {"id": tid, "homeAway": "home", "score": str(us), "team": {"id": tid, "abbreviation": abbr}},
                {"id": "999", "homeAway": "away", "score": str(them), "team": {"id": "999", "abbreviation": "TEST", "color": "ffc800"}}]}]}


TEST_REQ = "/home/fpp/media/config/house-scores-test.request"


def _wait(d, until, limit=600, standalone=False):
    """Wait until `until()` - the service's own director thread does the work (standalone: tick it here)."""
    t0 = time.time()
    while time.time() - t0 < limit and not until():
        if standalone:
            d.tick()
        time.sleep(0.5)


def _standalone_director():
    cfg = load_cfg()
    out = FppOutput(cfg, log=log)
    out.setup()
    d = Director(out, cfg, log)
    d.test_mode = True
    return d


def _test_busy(d):
    return any(a.get("test") for a in d.queue + [d.pending, d.current] if a)


def run_test(d=None):
    """'Test' button: after the current song, a fake Utah score break, then the touchdown celebration, then the
    show carries on. Runs through the service's queue, so it lines up behind real moments instead of colliding."""
    standalone = d is None
    d = d or _standalone_director()
    log("TEST: starting")
    team = se.make_team(dict([t for t in se.DEFAULT_TEAMS if t["key"] == "utah_fb"][0], key="utah_fb_test", seq="utah_fb"))
    g = se.Game(_fake_event("UTAH", "254", 27, 21), team)
    with d.lock:
        d.test_running = "touchdown"
        d.queue.append({"kind": "break", "name": d.prefix + "break", "team": team, "game": g, "event": "SCORE", "test": True})
        d.add_moment(team, g, "TD")
        for a in d.queue:
            if a["team"]["key"] == "utah_fb_test":
                a["test"] = True
    _wait(d, lambda: not _test_busy(d), standalone=standalone)
    d.test_running = ""
    log("TEST: done")


def run_test_takeover(d=None):
    """'Takeover test': a fake game (the current test team, else Utah) takes over the house after the current song - two game-day
    loop items, a touchdown (window flash + TD celebration), one more loop item, the final -> win party, then the
    show carries on. About 4 minutes."""
    standalone = d is None
    d = d or _standalone_director()
    log("TAKEOVER TEST: starting")
    today = time.strftime("%Y-%m-%d")
    base = next((t for t in se.DEFAULT_TEAMS if t.get("auto_add") and t.get("until", today) >= today),
                next(t for t in se.DEFAULT_TEAMS if t["key"] == "utah_fb"))
    team = se.make_team(dict(base, key=base["key"] + "_test", seq=base["key"]))
    key, ab, tid = team["key"], team["abbr"], team["espn_id"]
    if not d.gameday_name(team):
        log(f"TAKEOVER TEST: 'Sports - {team['seq']}_gameday' playlist missing - is its sequence on FPP?")
        return
    d.test_running = "takeover"
    seen = {"n": 0, "last": None}
    def count():                                   # number of game-day items started so far
        c = d.current
        if c and c["kind"] == "gameday" and c is not seen["last"]:
            seen["last"] = c; seen["n"] += 1
        return seen["n"]
    try:
        d.handle(team, se.Game(_fake_event(ab, tid, 20, 21, detail="5:12 - 4th"), team), [])
        _wait(d, lambda: count() >= 3, standalone=standalone)
        log("TAKEOVER TEST: touchdown!")
        d.handle(team, se.Game(_fake_event(ab, tid, 27, 21, detail="3:40 - 4th"), team), [("TD", {})])
        _wait(d, lambda: count() >= 5, standalone=standalone)
        log("TAKEOVER TEST: final - win party next")
        d.handle(team, se.Game(_fake_event(ab, tid, 27, 21, state="post", detail="Final"), team), [("WIN", {})])
        _wait(d, lambda: bool(d.current and d.current["event"] == "WIN" and d.current["team"]["key"] == key),
              standalone=standalone)
    finally:
        with d.lock:
            d.parties.pop(key, None)     # one party is enough for a test
            d.takeovers.pop(key, None)
        _wait(d, lambda: not any(a["team"]["key"] == key for a in d.queue + [d.pending, d.current] if a),
              standalone=standalone)
        d.test_running = ""
    log("TAKEOVER TEST: done - back to the show")


def watch_loop(director, teams):
    """Neutral games (settings "watch", default: every College Football Playoff game) -> director.watch_update."""
    skip = {t["espn_id"] for t in teams if t.get("mode") == "takeover"}     # Utah / test team: their own takeover
    while True:
        live = False
        try:
            for spec in load_cfg().get("watch", se.DEFAULT_WATCH):
                if not spec.get("enabled", True):
                    continue
                games = se.watch_games(spec, skip_ids=skip)
                director.watch_update(spec, games)
                live = live or any(g.state == "in" for g in games)
        except Exception as e:
            log(f"playoff scores: {e!r}")
        time.sleep(30 if live else 300)


def watch_test_requests(director):
    """The status page drops a request file; the service runs the test with its own director."""
    while True:
        time.sleep(1)
        try:
            if not os.path.exists(TEST_REQ):
                continue
            with open(TEST_REQ) as f:
                req = json.load(f)
            os.remove(TEST_REQ)
            if director.muted:
                log("test request ignored - scores are switched off")
                continue
            if getattr(director, "test_running", ""):
                log("test request ignored - a test is already running")
                continue
            if time.time() - float(req.get("t", 0)) > 600:
                continue                           # stale request from before a restart
            fn = run_test_takeover if req.get("kind") == "takeover" else run_test
            threading.Thread(target=_safe_test, args=(fn, director), daemon=True).start()
        except Exception as e:
            log(f"test request: {e!r}")
            try:
                os.remove(TEST_REQ)
            except OSError:
                pass


def _safe_test(fn, director):
    try:
        fn(director)
    except Exception:
        director.test_running = ""
        log("TEST FAILED: " + traceback.format_exc().replace("\n", " | "))


if __name__ == "__main__" and ("--test" in sys.argv or "--test-takeover" in sys.argv):
    try:
        run_test_takeover() if "--test-takeover" in sys.argv else run_test()
    except Exception as e:
        import traceback
        log("TEST FAILED: " + "".join(traceback.format_exception(e)).replace("\n", " | "))
    sys.exit(0)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Crash guard: log the whole traceback and END THE PROCESS; systemd (Restart=always, 30 s) starts a clean
        # one. Restarting main() inside the same process left the old Director thread running next to the new one:
        # at the ASU game (Dec 22) the stale one never heard "game on" and kept drawing KICKOFF over the live score.
        log("crashed - the service restarts in 30 s: " + traceback.format_exc().replace("\n", " | "))
        os._exit(1)
