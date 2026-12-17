"""Director - decides WHEN the house shows sports, so nothing ever cuts into a song.

Everything goes between playlist items with FPP's "Insert Playlist After Current": FPP finishes the current
item, plays our playlist, then carries on with the show's NEXT item from its start. Our playlists keep their one
item in the lead-out section (see fpp_output._ensure_playlist), so while one of ours plays we can insert the next
one and FPP swaps it in flat: that's how the game-day loop and back-to-back moments chain. FPP keeps one pending
insert, so the Director hands it one action at a time and watches /api/fppd/status (current_playlist.playlist).

Actions
  break        "Sports - break" (or its twin "break_b"): 15 s pause; house dark, window shows the scoreboard
               (or a window-only flash when an event has no whole-house celebration yet).
  celebration  "Sports - <team>_<event>" (e.g. Sports - utah_fb_td) - it has its own window, overlay off
               (a win party's first 8 s: the plugin draws the FINAL score on the window).
  gameday      "Sports - <team>_gameday" / "_gameday_b": the takeover loop item (house only; the plugin keeps the
               live score on the window the whole time).

Modes (team "mode" in settings)
  takeover     from the first song boundary after kickoff to the final, the house plays the team's game-day loop
               instead of the show (halftime too); touchdowns -> window flash at once + the TD celebration after the
               current loop item; field goals / safeties -> window flash only. If the show's schedule ends while the
               game is on, the loop keeps going until the final, never past midnight (house_hours). Needs the
               "<team>_gameday" celebration; without it the team behaves like "breaks". Other teams during a takeover:
               celebrations still play between loop items, score breaks are skipped.
  breaks       (UK, USU) a score break between every show item while the game is on; runs / lead / halftime /
               win go between items too.
  periods      (NBA, Bills) a score break after each quarter/half; extra events per team "celebrate"; win -> party.
Nothing starts while FPP is idle, except on a takeover night (show ran this evening) inside house hours.
"""
import threading, time
import scoreboard_art as sa
from fpp_output import window_celebration, DISABLED

BREAK = "break"
BREAK_SECONDS = 15
PARTY_MIN_GAP = 300          # seconds between any two win parties (several winners take turns)
SHOW_SEEN_S = 4 * 3600       # a takeover may run on after the show stops if the show played within this long
PARTY_SCORE = (1.0, 8.0)     # win party: the plugin draws the FINAL score on the window during these seconds
EVENT_SEQ = {"TD": "td", "FG": "fg", "GOAL": "goal", "RUN": "run", "TAKE_LEAD": "lead", "WIN": "win"}
MODE_EVENTS = {     # which detected events earn a moment between songs, per mode (WIN is always a party)
    "takeover": {"TD"},
    "breaks":   {"RUN", "TAKE_LEAD", "HALFTIME", "GAME_START", "GOAL", "TD"},
    "periods":  {"END_PERIOD", "HALFTIME"},
}
TAKEOVER_FLASH = {"TD", "FG", "SAFETY_OR_2PT"}     # window flash right away during a takeover (loop keeps running)


class Director:
    def __init__(self, out, cfg, log=print):
        self.out, self.cfg, self.log = out, cfg, log
        self.prefix = out.prefix
        self.lock = threading.RLock()
        self.queue = []            # actions waiting to be handed to FPP
        self.pending = None        # action handed to FPP, not playing yet
        self.current = None        # our action that is playing now
        self.live = {}             # team key -> latest Game (breaks mode: a break every show item)
        self.takeovers = {}        # team key -> latest Game while a takeover team's game is on
        self.flash = None          # (frames, t0) window flash during a takeover
        self.parties = {}          # team key -> {"team", "game", "every", "next"} for tonight's win parties
        self.last_party = 0
        self.last_item = None      # (playlist, index) of the show item we last saw
        self.show_seen = 0         # last time the show (not one of ours) was playing
        self.status = {}
        self.out.ensure_break_playlist(BREAK_SECONDS)

    # ------------------------------------------------------------------ from the score engine
    def gameday_name(self, team):
        n = f"{self.prefix}{team.get('seq', team['key'])}_gameday"
        return n if n in self.out.playlists() else None

    def handle(self, team, game, events):
        mode = team.get("mode", "breaks")
        names = [e[0] for e in events]
        key = team["key"]
        with self.lock:
            if mode == "takeover" and not self.gameday_name(team):
                mode = "breaks"                          # no game-day loop built for this team yet
            if game.state == "in" and mode == "takeover":
                if key not in self.takeovers:
                    self.log(f"{key}: game on - takeover starts after the current song")
                self.takeovers[key] = game
            elif key in self.takeovers and game.state != "in":
                self.log(f"{key}: game over - takeover ends after the current loop item")
                self.takeovers.pop(key, None)
            if game.state == "in" and mode == "breaks":
                self.live[key] = game
            elif game.state != "in":
                self.live.pop(key, None)
            if mode == "takeover" and game.state == "in":
                for name in names:
                    if name in TAKEOVER_FLASH:
                        self.flash = (window_celebration(game, name if name in ("TD", "FG") else "SCORE"), time.time())
            wanted = set(MODE_EVENTS.get(mode, set())) | set(team.get("celebrate", []))
            for name in names:
                if name in wanted:
                    self.add_moment(team, game, name)
            if "WIN" in names:
                every = 60 * float(team.get("party_every_min", 8 if mode != "periods" else 12))
                self.parties[key] = {"team": team, "game": game, "every": every, "next": 0}
                self.log(f"{key} won - win party every {every / 60:.0f} min for the rest of the night")
            elif names and names[-1] in ("LOSS", "DRAW"):
                self.add_moment(team, game, "FINAL")
            for a in self.queue + [x for x in (self.pending, self.current) if x]:
                if a["team"]["key"] == key:
                    a["game"] = game                     # queued / playing moments show the newest score

    def add_moment(self, team, game, event):
        seq = f"{team.get('seq', team['key'])}_{EVENT_SEQ[event]}" if event in EVENT_SEQ else None
        has_seq = seq and self.prefix + seq in self.out.playlists()
        if has_seq:
            act = {"kind": "celebration", "name": self.prefix + seq, "team": team, "game": game, "event": event}
        else:
            if self.takeovers and team["key"] not in self.takeovers:
                self.log(f"skipping {team['key']} {event} score break - another team has the house")
                return
            if event == "TD" and team["key"] in self.takeovers:
                return                                   # the window flash already showed it
            act = {"kind": BREAK, "name": self.prefix + BREAK, "team": team, "game": game, "event": event}
        if any(a["team"]["key"] == team["key"] and a["event"] == event for a in self.queue):
            return
        self.queue.append(act)
        self.log(f"queued {act['kind']} for {team['key']} {event} (plays after the current item)")

    # ------------------------------------------------------------------ loop (own thread, ~2x a second)
    def error(self, msg):
        self.last_error = f"{time.strftime('%H:%M:%S')} {msg}"
        if msg != getattr(self, "_last_logged", None):   # don't flood the log with the same error
            self.log(msg)
            self._last_logged = msg

    def state(self):
        """For the status page: what FPP is doing and what the Director is waiting on."""
        st = self.status or {}
        cp = st.get("current_playlist") or {}
        fmt = lambda a: a and f"{a['name']} ({a['team']['key']} {a['event']})"
        return {"fpp": st.get("status_name", "?"), "playlist": cp.get("playlist", ""),
                "item": f"{cp.get('index', '')}/{cp.get('count', '')}", "sequence": st.get("current_sequence", ""),
                "playing": fmt(self.current), "pending": fmt(self.pending),
                "queue": [fmt(a) for a in self.queue], "takeover": sorted(self.takeovers),
                "parties": sorted(self.parties), "last_insert": getattr(self, "last_insert", ""),
                "test": getattr(self, "test_running", ""),
                "last_error": getattr(self, "last_error", ""), "checked": time.strftime("%H:%M:%S")}

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                self.error(f"director: {e!r}")
                time.sleep(2)
            time.sleep(1.0)

    def takeover_game(self):
        if not self.takeovers:
            return None
        return sorted(self.takeovers.values(), key=lambda g: g.team.get("priority", 50))[0]

    def tick(self):
        st = self.out._req("GET", "/api/fppd/status")
        if not isinstance(st, dict):
            return
        self.status = st
        cur = (st.get("current_playlist") or {})
        name, index = cur.get("playlist", ""), cur.get("index", "")
        playing = st.get("status_name") == "playing"
        ours = playing and name.startswith(self.prefix)
        now = time.time()
        if playing and not ours:
            self.show_seen = now
        if playing:
            self.idle_since = None
        elif getattr(self, "idle_since", None) is None:
            self.idle_since = now
        with self.lock:
            # ---- what is playing now?
            if self.pending and playing and name == self.pending["name"]:
                if self.current:
                    self.end_action(self.current, handoff=True)
                self.current, self.pending = self.pending, None
                self.start_action(self.current)
            elif self.current and not (playing and name == self.current["name"]):
                self.end_action(self.current)            # it finished; the show (or nothing) took over
                self.current = None
            if self.pending and playing and not ours and (name, index) != self.last_item and self.last_item:
                self.pending["items_seen"] += 1          # the show moved on without playing ours
            if self.pending and (self.pending["items_seen"] >= 2 or now - self.pending["sent"] > 1200):
                act, self.pending = self.pending, None
                self.error(f"FPP never played {act['name']} - sending it again")
                act["tries"] = act.get("tries", 0) + 1
                if act["kind"] != "gameday" and act["tries"] < 3:
                    self.queue.insert(0, act)
            if self.pending and not playing and now - self.pending["sent"] > 1.5 and now - self.idle_since > 1.0:
                act, self.pending = self.pending, None   # FPP stopped (e.g. the schedule ended) before it played
                act["tries"] = act.get("tries", 0) + 1
                if act["kind"] != "gameday" and act["tries"] < 3:
                    self.queue.insert(0, act)            # a TD / party still plays - it is started next
                    self.log(f"FPP stopped before {act['name']} played - starting it again")
                else:
                    self.log(f"FPP stopped before {act['name']} played - dropping it")
            if self.current:
                self.during_action(self.current)

            # ---- may we hand FPP something?
            night = self.out.house_hours_now()
            takeover_night = (bool(self.takeovers or self.parties) and night and now - self.show_seen < SHOW_SEEN_S) \
                or (getattr(self, "test_mode", False) and bool(self.queue or self.takeovers or self.parties))
            if not playing and not takeover_night:
                if self.parties and not night:
                    self.log("show is done for the night - win parties over")
                    self.parties.clear()
                return
            if playing and not ours:
                item = (name, index)
                new_item = item != self.last_item
                self.last_item = item
            else:
                new_item = False
            if self.pending:
                return                                   # one pending insert at a time (FPP keeps only one)
            self.schedule_parties()
            act = self.next_action(new_item)
            if act:
                self.send(act)

    def next_action(self, new_show_item):
        tg = self.takeover_game()
        cur = self.current
        for i, a in enumerate(self.queue):               # queued moments first (never the same name twice in a row)
            if not cur or a["name"] != cur["name"]:
                return self.queue.pop(i)
            if a["kind"] == BREAK:
                a = self.queue.pop(i)
                a["name"] = self.prefix + BREAK + "_b"
                return a
        if tg:                                           # the game-day loop, alternating twins
            base = self.gameday_name(tg.team)
            if base:
                name = base + "_b" if cur and cur["name"] == base else base
                return {"kind": "gameday", "name": name, "team": tg.team, "game": tg, "event": "GAMEDAY"}
        if cur is None and new_show_item and self.live:
            g = sorted(self.live.values(), key=lambda g: g.team.get("priority", 50))[0]
            return {"kind": BREAK, "name": self.prefix + BREAK, "team": g.team, "game": g, "event": "SCORE"}
        return None

    def send(self, act):
        idle = (self.status or {}).get("status_name") != "playing"
        # FPP idle (e.g. after the scheduled show ended): "Insert" would start it, but FPP's player still holds
        # the schedule's stop time and stops it again within a second (Dec 16, 23:39). "Start Playlist" clears
        # that stop time. While FPP plays, "Insert Playlist After Current" puts it between items as usual.
        cmd = {"command": "Start Playlist", "args": [act["name"], "false", "false"]} if idle else \
              {"command": "Insert Playlist After Current", "args": [act["name"], "-1", "-1", "false"]}
        try:
            self.out._req("POST", "/api/command", cmd)
        except Exception as e:                       # not handed over: keep it queued and try again shortly
            if act["kind"] != "gameday":
                self.queue.insert(0, act)
            self.error(f"insert {act['name']} failed: {e!r}")
            return
        act["sent"], act["items_seen"] = time.time(), 0
        self.pending = act
        self.last_insert = f"{time.strftime('%H:%M:%S')} {act['name']}"
        if act["kind"] != "gameday" or not self.current or self.current["kind"] != "gameday":
            how = "start now (FPP idle)" if idle else "insert after current"
            self.log(f"{how}: {act['name']} ({act['team']['key']} {act['event']})")

    def schedule_parties(self):
        now = time.time()
        busy = [a for a in self.queue + [self.pending, self.current] if a]
        for key, p in self.parties.items():
            gap_ok = now - self.last_party >= PARTY_MIN_GAP or key.endswith("_test")   # a test doesn't wait its turn
            if now >= p["next"] and gap_ok and \
                    not any(a["event"] == "WIN" for a in busy):
                self.add_moment(p["team"], p["game"], "WIN")
                p["next"] = now + p["every"]
                self.last_party = now
                break                                    # one team per slot; others take the next turn

    # ------------------------------------------------------------------ what the window does
    def start_action(self, a):
        if a["kind"] != "gameday":
            self.log(f"playing {a['kind']}: {a['team']['key']} {a['event']}")
        a["t0"] = time.time()
        a["shown"] = None
        if a["kind"] == BREAK:
            a["frames"] = [] if a["event"] in ("SCORE", "FINAL") else window_celebration(a["game"], a["event"])
        elif a["kind"] == "celebration" and self.out.overlay_on:
            self.out.set_state(DISABLED)

    def during_action(self, a):
        el = time.time() - a["t0"]
        px = None
        if a["kind"] == "celebration":
            if a["event"] != "WIN" or not (PARTY_SCORE[0] <= el < PARTY_SCORE[1]):
                if self.out.overlay_on:
                    self.out.set_state(DISABLED)
                return
            px = sa.frame(a["game"])                     # win party: the real FINAL score, then the party's own window
        elif a["kind"] == "gameday":
            g = self.takeover_game() or a["game"]
            if self.flash:
                frames, t0 = self.flash
                t = 0.0
                for f, hold in frames:
                    if time.time() - t0 < t + hold:
                        px = f
                        break
                    t += hold
                if px is None:
                    self.flash = None
            px = px or sa.frame(g)
        else:                                            # break
            t = 0.0
            for f, hold in a.get("frames", []):
                if el < t + hold:
                    px = f
                    break
                t += hold
            px = px or sa.frame(a["game"])
        if px != a.get("shown") or not self.out.overlay_on:
            self.out.push_frame(px)
            self.out.last_score_t = time.time()
            a["shown"] = px

    def end_action(self, a, handoff=False):
        if not handoff and self.out.overlay_on:
            self.out.set_state(DISABLED)
        if a["kind"] != "gameday":
            self.log(f"done: {a['team']['key']} {a['event']}")
        elif not handoff:
            self.log(f"{a['team']['key']}: takeover over - back to the show")
