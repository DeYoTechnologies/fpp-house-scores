"""Director - decides WHEN the house shows sports, so nothing ever cuts into a song.

Everything goes between playlist items with FPP's "Insert Playlist After Current": FPP finishes the current
sequence, plays our playlist, then carries on with the NEXT item of the show from its start. FPP keeps only one
pending insert, so the Director feeds it one action at a time from its own queue and watches
/api/fppd/status (current_playlist.playlist) to see when the action plays and when it is over.

Actions
  break        "Sports - break": a 15 s pause item; the house is dark and the window shows the scoreboard
               (or a window-only flash when an event has no whole-house celebration yet).
  celebration  "Sports - <team>_<event>" (e.g. Sports - utah_fb_td) - its own window, overlay off.
  party        a win celebration repeated every N minutes for the rest of the night.

Modes (team "mode" in settings)
  takeover     (Utah football) game-day loop instead of the show - not built yet; behaves like "breaks" for now.
  breaks       (UK, USU) a score break between every show item while the game is on; runs / lead / halftime /
               win go between items too.
  periods      (NBA, Bills) a score break after each quarter/half; Bills touchdowns celebrate; win -> party.
Nothing is inserted while FPP isn't playing the show (FPP would start the playlist on its own).
"""
import threading, time, urllib.parse
import scoreboard_art as sa
from fpp_output import window_celebration, DISABLED

BREAK = "break"
BREAK_SECONDS = 15
PARTY_MIN_GAP = 300          # seconds between any two win parties (several winners take turns)
EVENT_SEQ = {"TD": "td", "FG": "fg", "GOAL": "goal", "RUN": "run", "TAKE_LEAD": "lead", "WIN": "win"}
MODE_EVENTS = {     # which detected events earn a moment between songs, per mode (WIN is always a party)
    "takeover": {"TD", "FG", "SAFETY_OR_2PT", "GAME_START", "HALFTIME", "END_PERIOD"},
    "breaks":   {"RUN", "TAKE_LEAD", "HALFTIME", "GAME_START", "GOAL", "TD"},
    "periods":  {"END_PERIOD", "HALFTIME"},
}


class Director:
    def __init__(self, out, cfg, log=print):
        self.out, self.cfg, self.log = out, cfg, log
        self.prefix = out.prefix
        self.lock = threading.RLock()
        self.queue = []            # actions waiting to be handed to FPP
        self.pending = None        # action handed to FPP (waiting to play, or playing)
        self.playing = False
        self.live = {}             # team key -> latest Game (breaks/takeover modes want a break every item)
        self.parties = {}          # team key -> {"game", "next"} for tonight's win parties
        self.last_party = 0
        self.last_item = None      # (playlist, index) of the show item we last saw
        self.status = {}
        self.out.ensure_break_playlist(BREAK_SECONDS)

    # ------------------------------------------------------------------ from the score engine
    def handle(self, team, game, events):
        mode = team.get("mode", "breaks")
        names = [e[0] for e in events]
        with self.lock:
            if game.state == "in" and mode in ("breaks", "takeover"):
                self.live[team["key"]] = game
            elif game.state != "in":
                self.live.pop(team["key"], None)
            wanted = set(MODE_EVENTS.get(mode, set())) | set(team.get("celebrate", []))
            for name in names:
                if name in wanted:
                    self.add_moment(team, game, name)
            if "WIN" in names:
                every = 60 * float(team.get("party_every_min", 8 if mode != "periods" else 12))
                self.parties[team["key"]] = {"team": team, "game": game, "every": every, "next": 0}
                self.log(f"{team['key']} won - win party every {every / 60:.0f} min for the rest of the night")
            elif names and names[-1] in ("LOSS", "DRAW"):
                self.add_moment(team, game, "FINAL")
            for k, a in [(k, a) for k, a in enumerate(self.queue) if a["team"]["key"] == team["key"]]:
                a["game"] = game                         # queued moments show the newest score

    def add_moment(self, team, game, event):
        seq = f"{team['key']}_{EVENT_SEQ[event]}" if event in EVENT_SEQ else None
        has_seq = seq and self.prefix + seq in self.out.playlists()
        if has_seq:
            act = {"kind": "celebration", "name": self.prefix + seq, "team": team, "game": game, "event": event}
        else:
            act = {"kind": BREAK, "name": self.prefix + BREAK, "team": team, "game": game, "event": event}
        if any(a["team"]["key"] == team["key"] and a["event"] == event for a in self.queue):
            return
        self.queue.append(act)
        self.log(f"queued {act['kind']} for {team['key']} {event} (plays after the current song)")

    # ------------------------------------------------------------------ loop (own thread, ~2x a second)
    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                self.log(f"director: {e!r}")
                time.sleep(5)
            time.sleep(0.5)

    def tick(self):
        st = self.out._req("GET", "/api/fppd/status")
        if not isinstance(st, dict):
            return
        self.status = st
        cur = (st.get("current_playlist") or {})
        name, index = cur.get("playlist", ""), cur.get("index", "")
        show_on = st.get("status_name") == "playing" or getattr(self, "tick_test", False)
        with self.lock:
            if self.pending:
                if name == self.pending["name"]:
                    if not self.playing:
                        self.playing = True
                        self.start_action(self.pending)
                    self.during_action(self.pending)
                    return
                if self.playing:                         # it finished and the show moved on
                    self.end_action(self.pending)
                    self.pending, self.playing = None, False
                elif not show_on:
                    self.log("show stopped before our insert played - dropping it")
                    self.pending = None
                else:
                    return                               # still waiting for the current song to end
            if not show_on:
                if self.parties and not self.out.house_hours_now():
                    self.log("show is done for the night - win parties over")
                    self.parties.clear()
                return
            item = (name, index)
            new_item = item != self.last_item
            self.last_item = item
            self.schedule_parties()
            if not self.queue and new_item and self.live:
                g = sorted(self.live.values(), key=lambda g: g.team.get("priority", 50))[0]
                self.queue.append({"kind": BREAK, "name": self.prefix + BREAK, "team": g.team, "game": g,
                                   "event": "SCORE"})
            if self.queue:
                self.pending = self.queue.pop(0)
                self.out._req("POST", "/api/command", {"command": "Insert Playlist After Current",
                                                       "args": [self.pending["name"], "-1", "-1", "false"]})
                self.log(f"insert after current: {self.pending['name']} ({self.pending['team']['key']} "
                         f"{self.pending['event']})")

    def schedule_parties(self):
        now = time.time()
        for key, p in self.parties.items():
            if now >= p["next"] and now - self.last_party >= PARTY_MIN_GAP and \
                    not any(a["event"] == "WIN" for a in self.queue + ([self.pending] if self.pending else [])):
                self.add_moment(p["team"], p["game"], "WIN")
                p["next"] = now + p["every"]
                self.last_party = now
                break                                    # one team per slot; others take the next turn

    # ------------------------------------------------------------------ what the window does
    def start_action(self, a):
        self.log(f"playing {a['kind']}: {a['team']['key']} {a['event']}")
        a["t0"] = time.time()
        if a["kind"] == "celebration":
            self.out.set_state(DISABLED) if self.out.overlay_on else None
        else:
            a["frames"] = [] if a["event"] in ("SCORE", "FINAL") else window_celebration(a["game"], a["event"])

    def during_action(self, a):
        if a["kind"] != BREAK:
            return
        el = time.time() - a["t0"]
        t, px = 0.0, None
        for f, hold in a.get("frames", []):
            if el < t + hold:
                px = f
                break
            t += hold
        px = px or sa.frame(a["game"])
        if px is not a.get("shown"):
            self.out.push_frame(px)
            a["shown"] = px

    def end_action(self, a):
        if self.out.overlay_on:
            self.out.set_state(DISABLED)
        self.log(f"done: {a['team']['key']} {a['event']}")
