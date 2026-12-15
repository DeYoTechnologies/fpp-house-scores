#!/usr/bin/env python3
"""Live sports scores for Taylor's house show - Phase 1: the score engine (no lights yet).

Watches Utah football (CFP), Kentucky men's basketball and Utah State men's basketball on ESPN's free
(unofficial) scoreboard feed, turns score changes into show events, and hands them to an Output.
Standard library only, so it can run on the FPP box itself (no pip installs).

    python3 score_engine.py live   [--dry-run] [--record DIR]      # poll ESPN, print/act on events
    python3 score_engine.py replay FILE.jsonl [--speed 20]          # re-run a recorded or synthetic game
    python3 score_engine.py today                                   # what's on today for our teams

Phase 2 replaces DryRunOutput with FppOutput (window overlay + celebration sequences).
ESPN field names below were written from the community docs of the hidden API; confirm them against a
real recorded game before the first live game (see PLAN.md).
"""
import argparse, json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

ESPN = "https://site.api.espn.com/apis/site/v2/sports/{sport}/scoreboard?dates={date}&groups={groups}&limit=500"

# ------------------------------------------------------------------------------------------- teams
TEAMS = [
    # priority: lower wins the window when two games are live at once
    {"key": "utah_fb", "label": "UTAH", "kind": "football", "sport": "football/college-football",
     "groups": "80", "espn_id": "254", "abbr": "UTAH", "color": (255, 16, 16), "priority": 1},
    {"key": "uk_mbb", "label": "UK", "kind": "basketball", "sport": "basketball/mens-college-basketball",
     "groups": "50", "espn_id": "96", "abbr": "UK", "color": (32, 96, 255), "priority": 2},
    {"key": "usu_mbb", "label": "USU", "kind": "basketball", "sport": "basketball/mens-college-basketball",
     "groups": "50", "espn_id": "328", "abbr": "USU", "color": (90, 160, 255), "priority": 3},
]

# Event -> what the house does. seq = celebration sequence on FPP (built in xLights, Phase 3);
# None = just update the window score. {team} is filled with the team key.
RULES = {
    "football": {
        "TD": "{team}_td", "FG": "{team}_fg", "SAFETY_OR_2PT": "{team}_score_small",
        "PAT": None, "SCORE": "{team}_score_small",
        "OPP_SCORE": None, "TAKE_LEAD": None, "LOSE_LEAD": None,
        "END_PERIOD": "score_card", "HALFTIME": "score_card",
        "GAME_START": "{team}_kickoff", "WIN": "{team}_win", "LOSS": None,
    },
    "basketball": {
        "BASKET": None, "OPP_SCORE": None,
        "RUN": "{team}_run", "TAKE_LEAD": "{team}_lead", "LOSE_LEAD": None,
        "HALFTIME": "score_card", "END_PERIOD": "score_card",
        "GAME_START": "{team}_tipoff", "WIN": "{team}_win", "LOSS": None,
    },
}
RUN_THRESHOLD = 8          # basketball: unanswered points that count as a run
LATE_LEAD_PERIOD = 2       # basketball: lead changes only celebrate from this period on (2nd half / OT)
BLOWOUT_MARGIN = 20        # basketball: no run celebrations once we're up by more than this
LEAD_COOLDOWN_S = 240      # basketball: at most one lead-change celebration per 4 real minutes (see-saw games)

# ------------------------------------------------------------------------------------------- data
def hex_to_led(hexstr, fallback):
    """ESPN team colors are print colors (navy, maroon...). Push them bright and saturated for LEDs."""
    try:
        r, g, b = (int(hexstr[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return fallback
    mx = max(r, g, b)
    if mx < 20 or (max(r, g, b) - min(r, g, b)) < 30:   # black / gray / white -> not usable as an identity color
        return fallback
    k = 255.0 / mx
    r, g, b = (int(c * k) for c in (r, g, b))
    mn = min(r, g, b)
    r, g, b = (max(0, int(c - mn * 0.7)) for c in (r, g, b))  # pull the floor down = more saturation
    return (r, g, b)


class Game:
    """One game from our team's point of view."""
    def __init__(self, ev, team):
        self.team = team
        st = ev.get("status", {})
        ty = st.get("type", {})
        comp = ev["competitions"][0]
        us = them = None
        for c in comp["competitors"]:
            tid = str(c.get("id") or c.get("team", {}).get("id"))
            if tid == team["espn_id"]:
                us = c
            else:
                them = c
        if us is None:
            raise KeyError("team not in event")
        self.id = str(ev["id"])
        self.start = ev.get("date", "")
        self.state = ty.get("state", "pre")                # pre / in / post
        self.status_name = ty.get("name", "")              # STATUS_IN_PROGRESS, STATUS_HALFTIME, STATUS_END_PERIOD, STATUS_FINAL
        self.detail = ty.get("shortDetail") or ty.get("detail") or ""
        self.completed = bool(ty.get("completed"))
        self.period = int(st.get("period") or 0)
        self.clock = st.get("displayClock", "")
        self.us_score = int(us.get("score") or 0)
        self.them_score = int(them.get("score") or 0)
        self.us_home = us.get("homeAway") == "home"
        ot = them.get("team", {})
        self.them_abbr = (ot.get("abbreviation") or "OPP")[:5].upper()
        self.them_color = hex_to_led(ot.get("color", ""), (200, 200, 200))
        self.us_winner = bool(us.get("winner"))
        self.possession_us = None
        sit = comp.get("situation") or {}
        if "possession" in sit:
            self.possession_us = str(sit["possession"]) == team["espn_id"]

    @property
    def margin(self):
        return self.us_score - self.them_score

    def is_halftime(self):
        return "HALFTIME" in self.status_name or self.detail.lower().startswith("half")

    def is_period_break(self):
        return "END_PERIOD" in self.status_name or self.detail.lower().startswith("end of")

    def summary(self):
        return f"{self.team['abbr']} {self.us_score} - {self.them_abbr} {self.them_score} ({self.detail or self.state})"


# ------------------------------------------------------------------------------------------- events
class Detector:
    """Compares each new snapshot of a game with the last one and names what happened."""
    def __init__(self, team):
        self.team = team
        self.prev = None
        self.run_us = 0
        self.run_them = 0
        self.run_fired = False
        self.break_seen = None      # (period, kind) so a break fires once

    def update(self, g):
        p, ev = self.prev, []
        self.prev = g
        if p is None:                       # first look (e.g. service just restarted): no history, celebrate nothing
            return ev
        if p.state == "pre" and g.state == "in":
            ev.append(("GAME_START", {}))
        du, dt = g.us_score - p.us_score, g.them_score - p.them_score
        if du < 0 or dt < 0:                # score correction from ESPN: just redraw
            ev.append(("CORRECTION", {"us": du, "them": dt}))
            du, dt = max(du, 0), max(dt, 0)
        kind = self.team["kind"]
        if du > 0:
            ev.append((self.classify(du), {"points": du}))
        if dt > 0:
            ev.append(("OPP_SCORE", {"points": dt}))
        if kind == "basketball":
            ev += self.track_run(du, dt)
        if (du or dt) and g.state == "in":
            if p.margin <= 0 < g.margin and (kind == "football" or g.period >= LATE_LEAD_PERIOD):
                ev.append(("TAKE_LEAD", {"margin": g.margin}))
            elif p.margin > 0 >= g.margin:
                ev.append(("LOSE_LEAD", {"margin": g.margin}))
        if g.state == "in":
            if g.is_halftime() and self.break_seen != (g.period, "half"):
                self.break_seen = (g.period, "half"); ev.append(("HALFTIME", {}))
            elif g.is_period_break() and not g.is_halftime() and self.break_seen != (g.period, "end"):
                self.break_seen = (g.period, "end"); ev.append(("END_PERIOD", {"period": g.period}))
        if p.state != "post" and g.state == "post":
            ev.append(("WIN" if g.margin > 0 else "LOSS", {"final": g.summary()}))
        return ev

    def classify(self, pts):
        if self.team["kind"] == "basketball":
            return "BASKET"
        if pts >= 6:            # 6 = TD; 7/8 = TD + try caught in one poll; 9+ = TD + more
            return "TD"
        return {3: "FG", 2: "SAFETY_OR_2PT", 1: "PAT"}.get(pts, "SCORE")

    def track_run(self, du, dt):
        out = []
        if du and not dt:
            if self.run_them:
                self.run_fired = False
            self.run_us += du; self.run_them = 0
            if self.run_us >= RUN_THRESHOLD and not self.run_fired:
                self.run_fired = True
                out.append(("RUN", {"run": f"{self.run_us}-0"}))
        elif dt and not du:
            self.run_them += dt; self.run_us = 0; self.run_fired = False
        elif du and dt:         # both scored between polls: run broken
            self.run_us = self.run_them = 0; self.run_fired = False
        return out


def actions_for(team, events):
    rules = RULES[team["kind"]]
    out = []
    for name, info in events:
        seq = rules.get(name)
        out.append({"event": name, "info": info,
                    "sequence": seq.format(team=team["key"]) if seq else None})
    # one celebration per poll: keep the biggest, the rest just update the score
    order = ["WIN", "TD", "RUN", "TAKE_LEAD", "FG", "SAFETY_OR_2PT", "SCORE", "GAME_START", "HALFTIME", "END_PERIOD"]
    ranked = sorted([a for a in out if a["sequence"]], key=lambda a: order.index(a["event"]) if a["event"] in order else 99)
    for a in ranked[1:]:
        a["sequence"] = None
    return out


# ------------------------------------------------------------------------------------------- outputs
class DryRunOutput:
    """Phase 1: print what the house would do."""
    def __init__(self):
        self.log = []

    def show_score(self, game):
        self.log.append(("score", game.summary()))
        print(f"    window -> {game.summary()}")

    def celebrate(self, game, sequence, event):
        self.log.append(("celebrate", sequence, event))
        print(f"  ** HOUSE -> play '{sequence}' ({event})")

    def idle(self):
        self.log.append(("idle",))


class FppOutput:
    """Phase 2 (not built yet): window score via an FPP Pixel Overlay Model, celebrations via the FPP API."""
    def __init__(self, host="127.0.0.1", model="Window-Matrix"):
        raise NotImplementedError("Phase 2 - see PLAN.md")


# ------------------------------------------------------------------------------------------- loop
class Show:
    def __init__(self, output, teams=TEAMS):
        self.out = output
        self.teams = teams
        self.detectors = {t["key"]: Detector(t) for t in teams}
        self.live = {}            # team key -> latest Game while in progress
        self.rotate_i = 0
        self.last_lead = {}

    def feed(self, team, game, now=None):
        now = time.time() if now is None else now
        events = self.detectors[team["key"]].update(game)
        if team["kind"] == "basketball" and game.margin > BLOWOUT_MARGIN:
            events = [e for e in events if e[0] != "RUN"]
        if team["kind"] == "basketball" and any(e[0] == "TAKE_LEAD" for e in events):
            last = self.last_lead.get(team["key"], -1e9)
            if now - last < LEAD_COOLDOWN_S:
                events = [e for e in events if e[0] != "TAKE_LEAD"]
            else:
                self.last_lead[team["key"]] = now
        if game.state == "in":
            self.live[team["key"]] = game
        else:
            self.live.pop(team["key"], None)
        acts = actions_for(team, events)
        for a in acts:
            print(f"  [{team['key']}] {a['event']} {a['info'] or ''}")
        try:
            for a in acts:
                if a["sequence"]:
                    self.out.celebrate(game, a["sequence"], a["event"])
            if events or game.state == "in":
                self.out.show_score(self.pick_window_game() or game)
        except Exception as e:          # FPP busy/rebooting: keep watching the game anyway
            print(f"  output error: {e}")
        return acts

    def pick_window_game(self):
        """Football takes the window outright; otherwise rotate between live basketball games."""
        if not self.live:
            return None
        games = sorted(self.live.values(), key=lambda g: g.team["priority"])
        if games[0].team["kind"] == "football":
            return games[0]
        self.rotate_i = (self.rotate_i + 1) % len(games)
        return games[self.rotate_i]


def fetch(team, day):
    url = ESPN.format(sport=team["sport"], date=day.strftime("%Y%m%d"), groups=team["groups"])
    req = urllib.request.Request(url, headers={"User-Agent": "DeYo-house-show/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def find_event(board, team):
    for ev in board.get("events", []):
        for c in ev.get("competitions", [{}])[0].get("competitors", []):
            if str(c.get("id") or c.get("team", {}).get("id")) == team["espn_id"]:
                return ev
    return None


def start_utc(g):
    try:
        return datetime.strptime(g.start[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def todays_games(now=None, teams=None):
    """Our teams' games that are live, starting within 12 h, or started within the last 8 h.
    (The football scoreboard is week-based, so 'today' can return games days away - filter on start time.)"""
    now = now or datetime.now()
    utc = datetime.now(timezone.utc)
    found, seen = [], set()
    for t in (teams or TEAMS):
        for day in (now - timedelta(days=1), now):   # late West-coast games roll past midnight Eastern
            try:
                ev = find_event(fetch(t, day), t)
            except (urllib.error.URLError, TimeoutError, ValueError) as e:
                print(f"  fetch failed for {t['key']}: {e}")
                continue
            if not ev or (t["key"], str(ev["id"])) in seen:
                continue
            g = Game(ev, t)
            st = start_utc(g)
            if g.state != "in" and st and not (-timedelta(hours=8) <= st - utc <= timedelta(hours=12)):
                continue
            seen.add((t["key"], str(ev["id"])))
            found.append((t, ev, g))
    return found


def run_live(output, record_dir=None, teams=None, status_cb=None, log=print):
    show = Show(output, teams or TEAMS)
    while True:
        try:
            games = todays_games(teams=teams)
        except Exception as e:          # never die: log, wait, retry
            log(f"poll failed: {e}")
            time.sleep(60)
            continue
        any_live = False
        soon = False
        for t, ev, g in games:
            show.feed(t, g)
            if record_dir:
                os.makedirs(record_dir, exist_ok=True)
                with open(os.path.join(record_dir, f"{t['key']}_{g.id}.jsonl"), "a") as f:
                    f.write(json.dumps({"t": time.time(), "team": t["key"], "event": ev}) + "\n")
            any_live |= g.state == "in"
            if g.state == "pre" and start_utc(g):
                soon |= (start_utc(g) - datetime.now(timezone.utc)) < timedelta(minutes=30)
        if not any_live:
            try:
                output.idle()
            except Exception as e:
                log(f"idle failed: {e}")
        if status_cb:
            status_cb(games, any_live)
        time.sleep(15 if any_live else 60 if soon else 600)


def run_replay(path, output, speed=20.0, quiet_wait=False):
    rows = [json.loads(l) for l in open(path) if l.strip()]
    teams = {t["key"]: t for t in TEAMS}
    show = Show(output)
    t0 = rows[0]["t"] if rows else 0
    last = t0
    for r in rows:
        if speed and not quiet_wait:
            time.sleep(max(0, (r["t"] - last) / speed))
        last = r["t"]
        t = teams[r["team"]]
        print(f"[{(r['t'] - t0) / 60:6.1f} min] {Game(r['event'], t).summary()}")
        show.feed(t, Game(r["event"], t), now=r["t"])
    return output


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    lv = sub.add_parser("live"); lv.add_argument("--dry-run", action="store_true"); lv.add_argument("--record")
    rp = sub.add_parser("replay"); rp.add_argument("file"); rp.add_argument("--speed", type=float, default=20)
    sub.add_parser("today")
    a = ap.parse_args()
    if a.cmd == "today":
        for t, ev, g in todays_games():
            print(t["key"], g.summary(), g.start)
    elif a.cmd == "replay":
        run_replay(a.file, DryRunOutput(), a.speed)
    else:
        run_live(DryRunOutput() if a.dry_run else FppOutput(), a.record)


if __name__ == "__main__":
    main()
