#!/usr/bin/env python3
"""House Scores daemon - runs forever on the FPP box (started by scripts/postStart.sh after fppd starts).

Config : /home/fpp/media/config/house-scores.json  (copied from config.default.json on first run;
         edit it from the plugin's status page in the FPP UI)
Status : /home/fpp/media/config/house-scores-status.json  (shown on the status page)
Log    : /home/fpp/media/logs/house-scores.log
Records: /home/fpp/media/logs/house-scores-games/*.jsonl  (every ESPN snapshot, for replaying games later)
"""
import fcntl, json, os, shutil, sys, time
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
    cel = dict(cfg.get("celebrations", {}))
    cel.update(user.get("celebrations", {}))
    cfg.update(user)
    cfg["celebrations"] = cel
    return cfg


def write_status(games, any_live, cfg):
    st = {"updated": datetime.now().isoformat(timespec="seconds"), "enabled": cfg.get("enabled", True),
          "live": any_live,
          "games": [{"team": t["key"], "summary": g.summary(), "state": g.state, "start_utc": g.start}
                    for t, ev, g in games]}
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATUS)


def main():
    lock = open("/tmp/house-scores.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)      # one copy only
    except OSError:
        log("already running")
        return
    cfg = load_cfg()
    log("House Scores starting")
    while not cfg.get("enabled", True):                       # paused from the status page
        write_status([], False, cfg)
        time.sleep(300)
        cfg = load_cfg()
    teams = se.teams_from_config(cfg, log)
    log("watching: " + ", ".join(f"{t['key']} ({t['league']}, {t['window']})" for t in teams))
    out = FppOutput(cfg, log=log)
    out.setup()                     # find / add the overlay model that covers the whole window
    director = Director(out, cfg, log)
    threading.Thread(target=director.run, daemon=True).start()
    se.run_live(out, record_dir=RECORDS, teams=teams, log=log, director=director,
                status_cb=lambda games, live: write_status(games, live, load_cfg()))


def run_test():
    """Status-page 'Test' button: after the current song, a fake Utah score break, then the touchdown celebration,
    then the show carries on. (If the show isn't running, it plays right away.)"""
    log(f"TEST: starting (user id {os.getuid()})")
    cfg = load_cfg()
    team = se.make_team(se.DEFAULT_TEAMS[0])
    def ev(us, them, detail):
        return {"id": "test", "date": "", "status": {"period": 4, "displayClock": "2:00",
                "type": {"state": "in", "name": "STATUS_IN_PROGRESS", "shortDetail": detail}},
                "competitions": [{"competitors": [
                    {"id": "254", "homeAway": "home", "score": str(us), "team": {"id": "254", "abbreviation": "UTAH"}},
                    {"id": "999", "homeAway": "away", "score": str(them), "team": {"id": "999", "abbreviation": "TEST", "color": "ffc800"}}]}]}
    out = FppOutput(cfg, log=log)
    out.setup()
    d = Director(out, cfg, log)
    g = se.Game(ev(27, 21, "1:42 - 4th"), team)
    d.queue.append({"kind": "break", "name": d.prefix + "break", "team": team, "game": g, "event": "SCORE"})
    d.add_moment(team, g, "TD")
    t0 = time.time()
    while time.time() - t0 < 600 and (d.queue or d.pending):
        st = out._req("GET", "/api/fppd/status")
        if isinstance(st, dict) and st.get("status_name") != "playing" and d.pending is None and d.queue:
            log("TEST: show isn't playing - starting the test playlist now")
        d.tick_test = True
        d.tick()
        time.sleep(0.5)
    log("TEST: done")


if __name__ == "__main__" and "--test" in sys.argv:
    try:
        run_test()
    except Exception as e:
        import traceback
        log("TEST FAILED: " + "".join(traceback.format_exception(e)).replace("\n", " | "))
    sys.exit(0)

if __name__ == "__main__":
    while True:                     # crash guard: log it, wait, start over
        try:
            main()
            break
        except Exception as e:
            log(f"crashed: {e!r} - restarting in 60 s")
            time.sleep(60)
