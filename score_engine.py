#!/usr/bin/env python3
"""Live sports scores for Taylor's house show - Phase 1: the score engine (no lights yet).

Watches the teams in the plugin settings (college football, NFL, college basketball, NBA, MLS) on ESPN's free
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

ESPN_SB = "https://site.api.espn.com/apis/site/v2/sports/{sport}/scoreboard?dates={date}&limit=500"
ESPN_TEAMS = "https://site.api.espn.com/apis/site/v2/sports/{sport}/teams?limit=1000"

# ------------------------------------------------------------------------------------------- leagues
# kind = which event rules apply; periods = regulation periods (4 quarters / 2 halves).
# run = unanswered points that count as a run; late_lead = first period where taking the lead celebrates.
LEAGUES = {
    "college-football":          {"sport": "football/college-football", "groups": "80", "kind": "football", "periods": 4},
    "nfl":                       {"sport": "football/nfl", "kind": "football", "periods": 4},
    "mens-college-basketball":   {"sport": "basketball/mens-college-basketball", "groups": "50", "kind": "basketball",
                                  "periods": 2, "run": 8, "late_lead": 2, "blowout": 20},
    "womens-college-basketball": {"sport": "basketball/womens-college-basketball", "groups": "50", "kind": "basketball",
                                  "periods": 4, "run": 8, "late_lead": 3, "blowout": 20},
    "nba":                       {"sport": "basketball/nba", "kind": "basketball", "periods": 4, "run": 10,
                                  "late_lead": 3, "blowout": 20},
    "mls":                       {"sport": "soccer/usa.1", "kind": "soccer", "periods": 2},
}

# ------------------------------------------------------------------------------------------- teams
# The real list lives in the plugin settings ("teams" in house-scores.json); these are the defaults.
# mode: "takeover" = game-day look instead of the show (Utah football); "breaks" = a score break between every
#       show item while the game is on (UK, USU); "periods" = a score break after each quarter/half (NBA, Bills).
#       Everything plays between songs, never on top of one. celebrate: extra events that get a celebration
#       (e.g. ["TD"]). party_every_min: after a win, the win celebration repeats this often for the rest of the night.
# priority: lower wins the window when two live games overlap. color: [r,g,b] for the LEDs.
# espn_id may be left out: the team is then looked up by league + abbr when the service starts.
DEFAULT_TEAMS = [
    {"key": "utah_fb",  "league": "college-football",        "abbr": "UTAH", "espn_id": "254",   "color": [255, 16, 16],  "priority": 1, "mode": "takeover", "party_every_min": 8,  "enabled": True},
    # takeover dress rehearsal before Utah's Dec 30 game: Cactus Bowl, UCF vs Minnesota, Sat Dec 26 7:30 PM ET. Added
    # to saved settings automatically; skipped after "until", removed from settings once a plugin update drops it
    {"key": "ucf_fb",   "league": "college-football",        "abbr": "UCF",  "espn_id": "2116",  "color": [255, 190, 0],  "priority": 0, "mode": "takeover", "party_every_min": 8,  "enabled": True, "auto_add": True, "until": "2026-12-27"},
    {"key": "bills",    "league": "nfl",                     "abbr": "BUF",  "espn_id": "2",     "color": [0, 70, 255],   "priority": 2, "mode": "periods",  "celebrate": ["TD"], "party_every_min": 12, "enabled": True},
    {"key": "uk_mbb",   "league": "mens-college-basketball", "abbr": "UK",   "espn_id": "96",    "color": [32, 96, 255],  "priority": 3, "mode": "breaks",   "party_every_min": 8,  "enabled": True},
    {"key": "usu_mbb",  "league": "mens-college-basketball", "abbr": "USU",  "espn_id": "328",   "color": [90, 160, 255], "priority": 4, "mode": "breaks",   "party_every_min": 8,  "enabled": True},
    {"key": "clt_fc",   "league": "mls",                     "abbr": "CLT",  "espn_id": "21300", "color": [0, 140, 255],  "priority": 5, "mode": "periods",  "celebrate": ["GOAL"], "party_every_min": 12, "enabled": True},
    {"key": "jazz",     "league": "nba",                     "abbr": "UTAH", "espn_id": "26",    "color": [140, 0, 255],  "priority": 6, "mode": "periods",  "party_every_min": 12, "enabled": True},
    {"key": "warriors", "league": "nba",                     "abbr": "GS",   "espn_id": "9",     "color": [255, 185, 0],  "priority": 7, "mode": "periods",  "party_every_min": 12, "enabled": True},
    {"key": "hornets",  "league": "nba",                     "abbr": "CHA",  "espn_id": "30",    "color": [0, 200, 200],  "priority": 8, "mode": "periods",  "party_every_min": 12, "enabled": True},
]


# Neutral games to keep an eye on (Taylor, Dec 19): every College Football Playoff game gets a short score break
# between songs about every 5 minutes, at halftime, and its final score for 2 hours afterwards. No celebrations,
# no rooting. Games of takeover teams (Utah, the test team) are left to their own takeover.
DEFAULT_WATCH = [
    {"key": "cfp", "league": "college-football", "match": "College Football Playoff", "every_min": 5,
     "final_every_min": 10, "final_hold_min": 120, "exclude": [], "enabled": True},
]


def watch_games(spec, skip_ids=(), now=None):
    """Games of the day whose ESPN note matches spec['match'], each as a Game seen from the AWAY team
    (top row of the scoreboard = away, bottom = home)."""
    now = now or datetime.now()
    lg = make_team({"key": spec["key"], "league": spec["league"], "abbr": "X", "espn_id": "0", "mode": "watch"})
    days = [now] + ([now - timedelta(days=1)] if now.hour < 4 else [])     # late games past midnight
    out, seen = [], set()
    for day in days:
        for ev in fetch(lg, day).get("events", []):
            comp = ev.get("competitions", [{}])[0]
            notes = " ".join(n.get("headline", "") for n in comp.get("notes", []))
            if spec["match"].lower() not in notes.lower() or ev.get("id") in seen:
                continue
            comps = comp.get("competitors", [])
            ids = [str(c.get("id") or c.get("team", {}).get("id") or "") for c in comps]
            abbrs = [c.get("team", {}).get("abbreviation", "") for c in comps]
            if len(comps) != 2 or "" in ids or set(ids) & set(skip_ids) or set(abbrs) & set(spec.get("exclude", [])):
                continue
            away = next((c for c in comps if c.get("homeAway") == "away"), comps[0])
            at = away.get("team", {})
            team = make_team({"key": f"{spec['key']}_{ev['id']}", "league": spec["league"], "abbr": at.get("abbreviation", "AWAY"),
                              "espn_id": str(away.get("id") or at.get("id")), "mode": "watch",
                              "color": list(hex_to_led(at.get("color", ""), (220, 220, 220)))})
            seen.add(ev.get("id"))
            out.append(Game(ev, team))
    return out


def make_team(d):
    """Settings entry -> full team dict (league info merged in)."""
    lg = LEAGUES[d["league"]]
    t = dict(lg)
    t.update(d)
    t["espn_id"] = str(t.get("espn_id", ""))
    t["abbr"] = str(t.get("abbr", t["key"])).upper()[:5]
    t["label"] = t["abbr"]
    t["color"] = tuple(t.get("color", (255, 255, 255)))
    t.setdefault("priority", 50)
    t.setdefault("window", "live")
    if "mode" not in t:                     # settings written before modes existed
        dflt = {d["key"]: d for d in DEFAULT_TEAMS}.get(t["key"], {})
        t["mode"] = dflt.get("mode") or ("periods" if t["window"] == "final" else "breaks")
        t.setdefault("celebrate", dflt.get("celebrate", []))
        t.setdefault("party_every_min", dflt.get("party_every_min", 10))
    t.setdefault("groups", "")
    return t


def resolve_espn_id(t, log=print):
    """Find a team's ESPN id from its league + abbreviation (for teams added in settings without one)."""
    url = ESPN_TEAMS.format(sport=t["sport"]) + (f"&groups={t['groups']}" if t.get("groups") else "")
    req = urllib.request.Request(url, headers={"User-Agent": "DeYo-house-show/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.load(r)
    for item in data["sports"][0]["leagues"][0]["teams"]:
        tm = item["team"]
        if tm.get("abbreviation", "").upper() == t["abbr"]:
            log(f"{t['key']}: ESPN id {tm['id']} ({tm.get('displayName')})")
            return str(tm["id"])
    raise KeyError(f"{t['key']}: no {t['league']} team with abbreviation {t['abbr']}")


def teams_from_config(cfg, log=print):
    """Enabled teams from settings. Accepts the old format (a list of keys) too."""
    raw = cfg.get("teams") or DEFAULT_TEAMS
    defaults = {d["key"]: d for d in DEFAULT_TEAMS}
    out = []
    for d in raw:
        if isinstance(d, str):                       # old format: just a key from the defaults
            d = defaults.get(d)
            if not d:
                continue
        if not d.get("enabled", True):
            continue
        if d.get("until") and time.strftime("%Y-%m-%d") > d["until"]:
            continue                                 # a temporary (test) team whose date has passed
        try:
            t = make_team(d)
            if not t["espn_id"]:
                t["espn_id"] = resolve_espn_id(t, log)
            out.append(t)
        except Exception as e:
            log(f"skipping team {d.get('key')}: {e!r}")
    return out


TEAMS = [make_team(d) for d in DEFAULT_TEAMS]

# Event -> what the house does. seq = celebration playlist on FPP ("Sports - <seq>");
# None = just update the window score. {team} is filled with the team key.
RULES = {
    "football": {
        "TD": "{team}_td", "FG": "{team}_fg", "SAFETY_OR_2PT": "{team}_score_small",
        "PAT": None, "TWO_PT": None, "SCORE": "{team}_score_small",
        "OPP_SCORE": None, "TAKE_LEAD": None, "LOSE_LEAD": None,
        "END_PERIOD": "score_card", "HALFTIME": "score_card",
        "GAME_START": "{team}_kickoff", "WIN": "{team}_win", "LOSS": None, "DRAW": None,
    },
    "basketball": {
        "BASKET": None, "OPP_SCORE": None,
        "RUN": "{team}_run", "TAKE_LEAD": "{team}_lead", "LOSE_LEAD": None,
        "HALFTIME": "score_card", "END_PERIOD": "score_card",
        "GAME_START": "{team}_tipoff", "WIN": "{team}_win", "LOSS": None, "DRAW": None,
    },
    "soccer": {
        "GOAL": "{team}_goal", "OPP_SCORE": None, "TAKE_LEAD": None, "LOSE_LEAD": None,
        "HALFTIME": "score_card", "END_PERIOD": None,
        "GAME_START": "{team}_kickoff", "WIN": "{team}_win", "LOSS": None, "DRAW": None,
    },
}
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
    if r == mx and g <= 0.3 * r and b <= 0.6 * r:
        b = min(b, 0.1 * r)              # maroon / crimson: any real blue in a red reads hot pink on the LEDs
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
        if any(w in ty.get("name", "") for w in ("POSTPONED", "CANCEL", "FORFEIT")):
            self.state = "off"                             # ESPN calls these "post" with 0-0: never a final score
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
        self.them_winner = bool(them.get("winner"))
        self.possession_us = None
        sit = comp.get("situation") or {}
        if "possession" in sit:
            self.possession_us = str(sit["possession"]) == team["espn_id"]

    def start_ts(self):
        """Scheduled start as epoch seconds (None if ESPN gave no usable date)."""
        try:
            return datetime.fromisoformat(self.start.replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            return None

    def hours_since_start(self):
        try:
            t = datetime.fromisoformat(self.start.replace("Z", "+00:00"))
            return (datetime.now(timezone.utc) - t).total_seconds() / 3600
        except (ValueError, TypeError):
            return 99

    @property
    def margin(self):
        return self.us_score - self.them_score

    def result(self):
        """WIN / LOSS / DRAW for a finished game (shootouts and the like go by ESPN's winner flag)."""
        if self.margin or not (self.us_winner or self.them_winner):
            return "WIN" if self.margin > 0 else "LOSS" if self.margin < 0 else "DRAW"
        return "WIN" if self.us_winner else "LOSS"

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
        self.try_open = False       # football: our last score was a touchdown and its extra point / 2-pt try is still to come

    def update(self, g):
        p, ev = self.prev, []
        self.prev = g
        if p is None:                       # first look (e.g. service just restarted): no history, celebrate nothing,
            if g.state == "post" and g.result() == "WIN" and g.hours_since_start() < 6:
                return [("WIN", {"final": g.summary(), "late": True})]   # ...except tonight's win party
            return ev
        if p.state == "pre" and g.state == "in":
            ev.append(("GAME_START", {}))
        du, dt = g.us_score - p.us_score, g.them_score - p.them_score
        if du < 0 or dt < 0:                # score correction from ESPN: just redraw
            ev.append(("CORRECTION", {"us": du, "them": dt}))
            du, dt = max(du, 0), max(dt, 0)
        kind = self.team["kind"]
        if du > 0:
            name = self.classify(du)
            if kind == "football":                       # +2 right after our TD = the 2-pt try, otherwise a safety
                if name == "SAFETY_OR_2PT" and self.try_open:
                    name = "TWO_PT"
                self.try_open = name == "TD" and du == 6
            ev.append((name, {"points": du}))
            if kind == "football" and du in (7, 8):      # touchdown and try caught in one poll
                ev.append(("PAT" if du == 7 else "TWO_PT", {"points": du - 6}))
        if dt > 0:
            self.try_open = False
            ev.append(("OPP_SCORE", {"points": dt}))
        if kind == "basketball":
            ev += self.track_run(du, dt)
        if (du or dt) and g.state == "in" and kind != "soccer":
            if p.margin <= 0 < g.margin and (kind == "football" or g.period >= self.team.get("late_lead", 2)):
                ev.append(("TAKE_LEAD", {"margin": g.margin}))
            elif p.margin > 0 >= g.margin:
                ev.append(("LOSE_LEAD", {"margin": g.margin}))
        if g.state == "in":
            if g.is_halftime() and self.break_seen != (g.period, "half"):
                self.break_seen = (g.period, "half"); ev.append(("HALFTIME", {}))
            elif g.is_period_break() and not g.is_halftime() and self.break_seen != (g.period, "end"):
                self.break_seen = (g.period, "end"); ev.append(("END_PERIOD", {"period": g.period}))
        if p.state != "post" and g.state == "post":
            ev.append((g.result(), {"final": g.summary()}))
        return ev

    def classify(self, pts):
        if self.team["kind"] == "basketball":
            return "BASKET"
        if self.team["kind"] == "soccer":
            return "GOAL"
        if pts >= 6:            # 6 = TD; 7/8 = TD + try caught in one poll; 9+ = TD + more
            return "TD"
        return {3: "FG", 2: "SAFETY_OR_2PT", 1: "PAT"}.get(pts, "SCORE")

    def track_run(self, du, dt):
        out = []
        if du and not dt:
            if self.run_them:
                self.run_fired = False
            self.run_us += du; self.run_them = 0
            if self.run_us >= self.team.get("run", 8) and not self.run_fired:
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
    order = ["WIN", "TD", "GOAL", "RUN", "TAKE_LEAD", "FG", "SAFETY_OR_2PT", "SCORE", "GAME_START", "HALFTIME", "END_PERIOD"]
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
    def __init__(self, output, teams=None, director=None):
        teams = teams or TEAMS
        self.director = director
        self.out = output
        self.teams = teams
        self.detectors = {}       # (team key, game id) -> Detector: last night's game never mixes with tonight's
        self.live = {}            # team key -> latest Game while in progress
        self.rotate_i = 0
        self.last_lead = {}

    def feed(self, team, game, now=None):
        now = time.time() if now is None else now
        events = self.detectors.setdefault((team["key"], game.id), Detector(team)).update(game)
        if team["kind"] == "basketball" and game.margin > team.get("blowout", 20):
            events = [e for e in events if e[0] != "RUN"]
        if self.director:                             # everything goes between songs (see director.py)
            for name, info in events:
                print(f"  [{team['key']}] {name} {info or ''}")
            self.director.handle(team, game, events)
            return events
        if team.get("window") == "final":             # quiet during the game; only the result counts
            events = [e for e in events if e[0] in ("WIN", "LOSS", "DRAW")]
            acts = actions_for(team, events)
            for a in acts:
                print(f"  [{team['key']}] {a['event']} {a['info'] or ''}")
            try:
                if events and not self.live:          # don't cover a live game on the window
                    for a in acts:
                        if a["sequence"]:
                            self.out.celebrate(game, a["sequence"], a["event"])
                    self.out.show_score(game)
            except Exception as e:
                print(f"  output error: {e}")
            return acts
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
    url = ESPN_SB.format(sport=team["sport"], date=day.strftime("%Y%m%d"))
    if team.get("groups"):
        url += f"&groups={team['groups']}"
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


def run_live(output, record_dir=None, teams=None, status_cb=None, log=print, director=None):
    show = Show(output, teams or TEAMS, director)
    while True:
        try:
            games = todays_games(teams=teams)
        except Exception as e:          # never die: log, wait, retry
            log(f"poll failed: {e}")
            time.sleep(60)
            continue
        any_live = False
        soon = False
        wake = 600.0
        for t, ev, g in games:
            show.feed(t, g)
            if record_dir:
                os.makedirs(record_dir, exist_ok=True)
                with open(os.path.join(record_dir, f"{t['key']}_{g.id}.jsonl"), "a") as f:
                    f.write(json.dumps({"t": time.time(), "team": t["key"], "event": ev}) + "\n")
            any_live |= g.state == "in"
            if g.state == "pre" and start_utc(g):
                left = (start_utc(g) - datetime.now(timezone.utc)).total_seconds()
                soon |= left < 45 * 60                      # pregame countdowns start at T-30
                if left > 45 * 60:
                    wake = min(wake, left - 45 * 60)            # wake up in time for it
                elif left < 2 * 60:
                    wake = min(wake, 15.0)                      # past the scheduled kickoff: catch "in progress" fast
        if not any_live:
            try:
                output.idle()
            except Exception as e:
                log(f"idle failed: {e}")
        if status_cb:
            status_cb(games, any_live)
        fast = [(t, ev, g) for t, ev, g in games if g.state == "in" and t.get("mode") == "takeover"]
        until = time.time() + (15 if any_live else min(wake, 30.0) if soon else max(15.0, wake))
        while fast and until - time.time() > 5:          # our game has the house: look at it alone every 5 s in between
            time.sleep(5)
            for t, ev, g in fast:
                try:
                    st = start_utc(g)
                    new = find_event(fetch(t, (st or datetime.now(timezone.utc)).astimezone()), t)
                    if new and str(new["id"]) == str(ev["id"]):
                        show.feed(t, Game(new, t))
                except Exception as e:
                    log(f"fast poll {t['key']}: {e!r}")
        time.sleep(max(0.0, until - time.time()))


def run_replay(path, output, speed=20.0, quiet_wait=False, teams=None):
    rows = [json.loads(l) for l in open(path) if l.strip()]
    teams = {t["key"]: t for t in (teams or TEAMS)}
    show = Show(output, list(teams.values()))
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
