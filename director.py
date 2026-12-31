"""Director - decides WHEN the house shows sports, so nothing ever cuts into a song (only into our own game-day loop).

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

  pregame      "Sports - <team>_pregame/_bridge/_final10/_kickoff" + "Sports - pad<n>": a takeover team's countdown
               (see Pregame below).

Pregame (takeover teams that have the four pregame playlists, e.g. Utah)
  From the first item boundary after kickoff - pregame_min (default 30): the 30 s pregame loop (its _b twin
  alternating), then 10 s "bridge" items and a short dark "pad" pause chosen so the 10 s final-countdown sequence
  starts exactly 10 s before the SCHEDULED kickoff (ESPN's start time), then the kickoff burst (with the fight song)
  at 0:00, then the game-day loop. The window counts down to the scheduled kickoff (drawn here, exact to the second;
  locked to the house during the last 10 s), then holds KICKOFF until ESPN says the game is on, then the live
  scoreboard. Nothing else is inserted during the countdown; other teams' score breaks wait / are skipped.

Modes (team "mode" in settings)
  takeover     from the first song boundary after kickoff to the final, the house plays the team's game-day loop
               instead of the show (halftime too). Touchdowns cut the loop short: window flash + TD celebration at once
               ("Next Playlist Item" after the insert, see cut_loop). Extra points, 2-pt tries and field goals do the
               same once "<team>_pat" / "_two" / "_fg" are built, else field goals flash the window and extra points
               only change the score. From the countdown to the end of the win party NO other team gets on the house.
               A win -> its party starts at once and runs back to back until midnight; the last one plays to its end.
               If the schedule ends while the game is on, the loop keeps going until the final, never past midnight
               (house_hours). Needs the "<team>_gameday" celebration; without it the team behaves like "breaks".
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
WATCH_PER_GAME = 6           # seconds each playoff game is on the window during a watch break (1-3 games)
PARTY_MIN_GAP = 300          # seconds between any two win parties (several winners take turns)
SHOW_SEEN_S = 4 * 3600       # a takeover may run on after the show stops if the show played within this long
PARTY_SCORE = (1.0, 6.5)     # win party: the plugin draws the FINAL score on the window during these seconds
EVENT_SEQ = {"TD": "td", "FG": "fg", "GOAL": "goal", "RUN": "run", "TAKE_LEAD": "lead", "WIN": "win",
             "PAT": "pat", "TWO_PT": "two"}
MODE_EVENTS = {     # which detected events earn a moment between songs, per mode (WIN is always a party)
    "takeover": {"TD"},
    "breaks":   {"RUN", "TAKE_LEAD", "HALFTIME", "GAME_START", "GOAL", "TD"},
    "periods":  {"END_PERIOD", "HALFTIME"},
}
TAKEOVER_FLASH = {"TD", "FG", "SAFETY_OR_2PT", "TWO_PT"}
TAKEOVER_SMALL = {"FG", "PAT", "TWO_PT"}              # these get a house celebration only once "<team>_fg/_pat/_two" is built
ACTIVE = ("playing", "stopping gracefully", "stopping gracefully after loop")
CUT_MIN_LEFT = 2.0           # don't skip the loop item when it is about to end by itself
MOMENT_MAX_AGE = 600         # a score break / celebration that couldn't play within 10 min is old news: drop it
FINAL_MAX_AGE = 1800         # ...a final score stays worth showing for 30 min
PREGAME_DUR = {"pregame": 30.0, "bridge": 10.0, "final10": 10.0, "kickoff": 41.0}   # seconds per pregame item
PAD_MAX = 10                                         # "Sports - pad1" .. "pad10": dark pauses before the last 10 s     # window flash right away during a takeover (loop keeps running)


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
        self.watch = {}            # event id -> {"game", "final_at", "half_shown", "final_shown"} (neutral games)
        self.watch_spec = {}
        self.last_watch = 0
        self.pregames = {}         # team key -> {"team", "game", "k" (scheduled kickoff, epoch s), "phase"}
        self.muted = not cfg.get("scores_on", True)      # master switch on the status page: nothing sports at all
        self.takeover_off = set(cfg.get("takeover_off", []))   # takeover teams switched off on the status page
        self.out.ensure_break_playlist(BREAK_SECONDS)
        for n in range(1, PAD_MAX + 1):      # lights-out pads before the final 10 s
            self.out._ensure_playlist(f"{self.prefix}pad{n}", {"type": "pause", "duration": n}, "House Scores pregame pad")
        for n in (1, 2, 3):        # watch breaks: 6 s per game shown
            for tw in ("", "_b"):
                self.out._ensure_playlist(f"{self.prefix}watch{n}{tw}",
                                          {"type": "pause", "duration": WATCH_PER_GAME * n}, "House Scores playoff scores")

    # ------------------------------------------------------------------ from the score engine
    def gameday_name(self, team):
        n = f"{self.prefix}{team.get('seq', team['key'])}_gameday"
        return n if n in self.out.playlists() else None

    def set_muted(self, muted):
        """Master switch (read every 5 s). OFF: no score, celebration, countdown, takeover or test ever goes to FPP and
        the window overlay is never touched. Games are still followed, so nothing piles up for when it goes ON."""
        with self.lock:
            if muted == self.muted:
                return
            self.muted = muted
            self.log("ALL SCORES OFF - the show plays with no interruptions" if muted else "scores ON")
            if muted:
                self.forget_all()

    def forget_all(self):
        self.queue, self.pending, self.current, self.flash = [], None, None, None
        for d in (self.live, self.takeovers, self.pregames, self.parties, self.watch):
            d.clear()

    def set_takeover_off(self, keys):
        """Status page toggle (read every 5 s): a takeover team switched off plays like a 'periods' team -
        the show keeps running, quarter/half scores and its TD/win celebrations go between songs."""
        keys = set(keys or [])
        if keys == self.takeover_off:
            return
        for k in keys - self.takeover_off:
            self.log(f"{k}: takeover switched OFF - the show carries on, scores between songs")
            self.takeovers.pop(k, None)
            self.pregames.pop(k, None)
        for k in self.takeover_off - keys:
            self.log(f"{k}: takeover switched ON")
        self.takeover_off = keys

    def pregame_name(self, team, part):
        n = f"{self.prefix}{team.get('seq', team['key'])}_{part}"
        return n if n in self.out.playlists() else None

    def has_pregame(self, team):
        return all(self.pregame_name(team, p) for p in ("pregame", "final10", "kickoff"))

    def drop_stale_pregames(self):
        """No ESPN update for 10 min after kickoff: stop holding KICKOFF (the poll loop died or the game vanished)."""
        now = time.time()
        for key, p in list(self.pregames.items()):
            if p["phase"] == "kicked" and now - p.get("seen", now) > 600:
                self.log(f"{key}: no game updates for 10 min after kickoff - dropping the KICKOFF hold")
                self.pregames.pop(key, None)

    def owners(self):
        """Teams that own the house right now (a takeover game, or a countdown before one)."""
        return set(self.takeovers) | set(self.pregames)

    def house_team(self):
        """Whose night it is: teams with a game / countdown on, else the winner whose party runs until midnight."""
        return self.owners() or {k for k in self.parties if self.is_nonstop(k)}

    def may_play(self, key):
        """During a countdown, a takeover or its win party NO other team gets on the house (Taylor, Dec 31)."""
        h = self.house_team()
        return not h or key in h

    def is_nonstop(self, key):
        """A takeover team's win party runs back to back until midnight (switching its takeover OFF on the status page
        turns that back into a party every party_every_min)."""
        p = self.parties.get(key)
        if not p or p["team"].get("mode") != "takeover" or key in self.takeover_off or key.endswith("_test"):
            return False
        base = f"{self.prefix}{p['team'].get('seq', key)}_win"
        return {base, base + "_b"} <= set(self.out.playlists())

    def pregame_update(self, team, game):
        """Called with every poll of a takeover team's game."""
        key, now = team["key"], time.time()
        k = game.start_ts()
        p = self.pregames.get(key)
        if p:
            p["game"], p["seen"] = game, now
            if k and p["phase"] == "count":
                p["k"] = k                               # ESPN moved the kickoff: count to the new time
            if game.state in ("post", "off") or now > p["k"] + 3 * 3600 or (p["phase"] == "kicked" and game.state == "in"):
                self.pregames.pop(key, None)             # the takeover (or nothing) owns the house now
            return
        if game.state != "pre" or not k or not self.has_pregame(team):
            return
        lead = 60 * float(team.get("pregame_min", 30))
        if k - lead <= now < k + 20 * 60:
            self.pregames[key] = {"team": team, "game": game, "k": k, "phase": "count", "seen": now}
            self.log(f"{key}: kickoff {time.strftime('%H:%M', time.localtime(k))} - pregame countdown starts after "
                     f"the current item")

    def handle(self, team, game, events):
        mode = team.get("mode", "breaks")
        names = [e[0] for e in events]
        key = team["key"]
        with self.lock:
            if self.muted:
                return
            extra = set()
            if mode == "takeover" and team["key"] in self.takeover_off:
                mode, extra = "periods", {"TD"}          # switched off on the status page: TDs still celebrate
            if mode == "takeover" and not self.gameday_name(team):
                mode = "breaks"                          # no game-day loop built for this team yet
            if mode == "takeover":
                self.pregame_update(team, game)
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
            wanted = set(MODE_EVENTS.get(mode, set())) | set(team.get("celebrate", [])) | extra
            if mode == "takeover":
                have = self.out.playlists()
                wanted |= {e for e in TAKEOVER_SMALL if f"{self.prefix}{team.get('seq', key)}_{EVENT_SEQ[e]}" in have}
            for name in names:
                if name in wanted:
                    self.add_moment(team, game, name)
            if "WIN" in names:
                every = 60 * float(team.get("party_every_min", 8 if mode != "periods" else 12))
                self.parties[key] = {"team": team, "game": game, "every": every, "next": 0}
                self.log(f"{key} won - win party " + ("back to back until midnight" if self.is_nonstop(key) else
                                                      f"every {every / 60:.0f} min for the rest of the night"))
            elif names and names[-1] in ("LOSS", "DRAW"):
                self.add_moment(team, game, "FINAL")
            for a in self.queue + [x for x in (self.pending, self.current) if x]:
                if a["team"]["key"] == key and a["game"].id == game.id:
                    a["game"] = game                     # same game only (Dec 23: tonight's 0-0 replaced a final). queued / playing moments show the newest score

    def watch_update(self, spec, games):
        """Neutral games (every CFP game): a short score break about every `every_min` minutes while any is on,
        right away at halftime and at the final, and finals stay in the rotation for `final_hold_min`."""
        now = time.time()
        with self.lock:
            if self.muted:
                return
            self.watch_spec = spec
            for g in games:
                if g.state not in ("in", "post"):
                    continue
                w = self.watch.setdefault(g.id, {"half_shown": False, "final_shown": False, "final_at": None})
                if g.state == "post" and w["final_at"] is None:
                    # first seen already final (e.g. a restart): estimate when it ended (~3.5 h after kickoff)
                    w["final_at"] = now - max(0.0, g.hours_since_start() - 3.5) * 3600
                    if now - w["final_at"] > 60:
                        w["final_shown"] = True          # not news any more - just stays in the rotation
                if g.status_name != "STATUS_HALFTIME":
                    w["half_shown"] = w["half_shown"] and g.period <= 2
                w["game"] = g
            hold = 60 * float(spec.get("final_hold_min", 120))
            for k, w in list(self.watch.items()):
                if w["final_at"] and now - w["final_at"] > hold:
                    del self.watch[k]

    def watch_due(self):
        if self.owners() or not self.watch:
            return None                                  # a takeover game (or its countdown) owns the house
        now, spec = time.time(), self.watch_spec
        ws = sorted(self.watch.values(), key=lambda w: (w["game"].state != "in", w["game"].start))
        live = [w for w in ws if w["game"].state == "in"]
        urgent = [w for w in live if w["game"].status_name == "STATUS_HALFTIME" and not w["half_shown"]] + \
                 [w for w in ws if w["game"].state == "post" and not w["final_shown"]]
        every = 60 * float(spec.get("every_min", 5) if live else spec.get("final_every_min", 10))
        if not urgent and now - self.last_watch < every:
            return None
        pick = (urgent + [w for w in ws if w not in urgent])[:3]
        name = f"{self.prefix}watch{len(pick)}"
        if self.current and self.current["name"] == name:
            name += "_b"
        g0 = pick[0]["game"]
        return {"kind": BREAK, "name": name, "team": g0.team, "game": g0, "event": "WATCH", "watch": pick}

    def drop_old_moments(self):
        """Nothing waits in the queue for hours: last night's scores must not open the next show (Dec 23, 15:31),
        and a game that hasn't started never gets a moment (a takeover team's countdown doesn't use the queue)."""
        now, keep = time.time(), []
        for a in self.queue:
            age = now - a.setdefault("queued", now)
            limit = FINAL_MAX_AGE if a["event"] in ("FINAL", "WIN") else MOMENT_MAX_AGE
            if age > limit or a["game"].state not in ("in", "post"):
                self.log(f"dropped {a['team']['key']} {a['event']} - "
                         + (f"{age / 60:.0f} min old" if age > limit else "game not started"))
            else:
                keep.append(a)
        self.queue = keep

    def add_moment(self, team, game, event):
        if self.muted or game.state not in ("in", "post"):
            return                                       # not started / postponed: never interrupt the show
        if not self.may_play(team["key"]):
            self.log(f"skipping {team['key']} {event} - another team has the house")
            return
        seq = f"{team.get('seq', team['key'])}_{EVENT_SEQ[event]}" if event in EVENT_SEQ else None
        has_seq = seq and self.prefix + seq in self.out.playlists()
        if has_seq:
            act = {"kind": "celebration", "name": self.prefix + seq, "team": team, "game": game, "event": event}
        else:
            if event == "TD" and team["key"] in self.takeovers:
                return                                   # the window flash already showed it
            act = {"kind": BREAK, "name": self.prefix + BREAK, "team": team, "game": game, "event": event}
        same = lambda a: a and a["team"]["key"] == team["key"] and a["event"] == event and a["kind"] == act["kind"]
        if any(same(a) for a in self.queue) or same(self.pending) or same(self.current):
            return                                       # already queued, handed to FPP or playing (UK WIN went in twice)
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
        return {"scores_on": not self.muted, "fpp": st.get("status_name", "?"), "playlist": cp.get("playlist", ""),
                "item": f"{cp.get('index', '')}/{cp.get('count', '')}", "sequence": st.get("current_sequence", ""),
                "playing": fmt(self.current), "pending": fmt(self.pending),
                "queue": [fmt(a) for a in self.queue], "takeover": sorted(self.takeovers),
                "parties": sorted(self.parties), "last_insert": getattr(self, "last_insert", ""),
                "pregame": [f"{k} kickoff {time.strftime('%H:%M', time.localtime(p['k']))} "
                            + (f"in {int(max(0, p['k'] - time.time()) // 60)}:{int(max(0, p['k'] - time.time()) % 60):02d}"
                               if p["phase"] == "count" else "- KICKOFF played") for k, p in self.pregames.items()],
                "test": getattr(self, "test_running", ""),
                "watch": [w["game"].team["abbr"] + f" {w['game'].us_score}-{w['game'].them_score} " + w["game"].them_abbr
                          + f" ({w['game'].detail})" for w in self.watch.values()],
                "last_error": getattr(self, "last_error", ""), "checked": time.strftime("%H:%M:%S")}

    def run(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                self.error(f"director: {e!r}")
                time.sleep(2)
            cur = self.current                           # win party: let go of the window well before its 8.0 s explosion
            time.sleep(0.25 if self.pregames or self.takeovers or (cur and cur["event"] == "WIN") else 1.0)

    def takeover_game(self):
        if not self.takeovers:
            return None
        return sorted(self.takeovers.values(), key=lambda g: g.team.get("priority", 50))[0]

    def tick(self):
        self.drop_stale_pregames()
        self.out.playlists()          # cached; (re)writes the celebration/pregame playlists every 10 min
        st = self.out._req("GET", "/api/fppd/status")
        if not isinstance(st, dict):
            return
        self.status = st
        cur = (st.get("current_playlist") or {})
        name, index = cur.get("playlist", ""), cur.get("index", "")
        ours = st.get("status_name") in ACTIVE and name.startswith(self.prefix)
        # At the schedule's end FPP says "stopping gracefully" but still plays our item to its end, and still takes the
        # next insert. Reading that as "stopped" restarted a party on top of itself at 23:59 (Dec 30).
        playing = st.get("status_name") == "playing" or ours
        show_ending = st.get("status_name") in ACTIVE and not playing
        now = time.time()
        if playing and not ours:
            self.show_seen = now
        if playing:
            self.idle_since = None
        elif getattr(self, "idle_since", None) is None:
            self.idle_since = now
        with self.lock:
            if self.muted:
                self.forget_all()
                if self.out.overlay_on:
                    self.out.set_state(DISABLED)
                return
            self.drop_old_moments()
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
                if act["kind"] not in ("gameday", "pregame") and act["tries"] < 3:
                    self.queue.insert(0, act)
                self.unkick(act)
            if self.pending and not playing and now - self.pending["sent"] > 1.5 and now - self.idle_since > 1.0:
                act, self.pending = self.pending, None   # FPP stopped (e.g. the schedule ended) before it played
                act["tries"] = act.get("tries", 0) + 1
                self.unkick(act)
                if act["kind"] not in ("gameday", "pregame") and act["tries"] < 3:
                    self.queue.insert(0, act)            # a TD / party still plays - it is started next
                    self.log(f"FPP stopped before {act['name']} played - starting it again")
                else:
                    self.log(f"FPP stopped before {act['name']} played - dropping it")
            if self.current:
                self.during_action(self.current)
            elif playing and name in self.cfg.get("fallback_playlists", []) and self.owner_game():
                self.draw_owner_window()                 # the fallback loop: same window as our game-day items

            # ---- a touchdown (or the win) doesn't wait for the loop: skip the rest of the game-day item
            self.cut_loop(name)

            # ---- may we hand FPP something?
            if show_ending:
                return                                   # the show is finishing its last song: let it
            night = self.out.house_hours_now()
            takeover_night = (bool(self.takeovers or self.parties or self.pregames) and night and now - self.show_seen < SHOW_SEEN_S) \
                or (getattr(self, "test_mode", False) and bool(self.queue or self.takeovers or self.parties))
            if not playing and not takeover_night:
                if self.parties and not night:
                    self.log("show is done for the night - win parties over")
                    self.parties.clear()
                return
            if playing and not night and not getattr(self, "test_mode", False):
                # past house hours the overnight loop plays: nothing is ever put into it (Dec 30)
                if self.parties or self.queue:
                    self.log("past house hours - no more parties or scores tonight")
                    self.parties.clear()
                    self.queue.clear()
                return
            if playing and not ours:
                item = (name, index)
                new_item = item != self.last_item
                self.last_item = item
            else:
                new_item = False
            if self.pending and not self.overrides_pending():
                return                                   # one pending insert at a time (FPP keeps only one)
            act = self.nonstop_party()
            if not act:
                self.schedule_parties()
                act = self.next_action(new_item)
            if act:
                self.send(act)

    def owner_game(self):
        """The game that owns the house (takeover, or the countdown / post-kickoff wait before one)."""
        tg = self.takeover_game()
        if tg:
            return tg
        if self.pregames:
            return sorted((p["game"] for p in self.pregames.values()), key=lambda g: g.team.get("priority", 50))[0]
        return None

    def current_ends(self):
        """When the item playing now ends (epoch s): ours from its known length, the show's from FPP's status."""
        now, cur = time.time(), self.current
        if cur and cur.get("dur") and cur.get("t0"):
            return cur["t0"] + cur["dur"]
        st = self.status or {}
        if st.get("status_name") not in ACTIVE:
            return now
        try:
            return now + float(st.get("seconds_remaining", 0))
        except (TypeError, ValueError):
            return now

    def pregame_step(self):
        """Next countdown item so that the final 10 s sequence starts exactly 10 s before the scheduled kickoff."""
        for key, p in sorted(self.pregames.items(), key=lambda kv: kv[1]["team"].get("priority", 50)):
            if p["phase"] != "count":
                continue
            team, cur = p["team"], self.current
            r = p["k"] - self.current_ends()             # seconds from the end of what plays now to kickoff
            if r >= 10 + PREGAME_DUR["pregame"]:
                part, dur = "pregame", PREGAME_DUR["pregame"]
            elif r >= 10 + PREGAME_DUR["bridge"] + 0.5 and self.pregame_name(team, "bridge"):
                part, dur = "bridge", PREGAME_DUR["bridge"]
            elif r >= 10.5:
                n = max(1, min(PAD_MAX, int(round(r - 10))))
                return {"kind": "pregame", "name": f"{self.prefix}pad{n}", "team": team, "game": p["game"],
                        "event": f"PAD{n}", "dur": float(n), "part": "pad"}
            elif r >= 3:
                part, dur = "final10", PREGAME_DUR["final10"]
            else:
                part, dur = "kickoff", PREGAME_DUR["kickoff"]
            name = self.pregame_name(team, part)
            if part in ("pregame", "bridge") and cur and cur["name"] == name:
                name += "_b"                             # twins: back-to-back items need different names
            return {"kind": "pregame", "name": name, "team": team, "game": p["game"], "event": part.upper(),
                    "dur": dur, "part": part}
        return None

    def next_action(self, new_show_item):
        step = self.pregame_step()
        if step:
            return step                                  # the countdown waits for nothing (moments queue up)
        tg = self.owner_game()
        cur = self.current
        for a in [a for a in self.queue if not self.may_play(a["team"]["key"])]:
            self.log(f"dropped {a['team']['key']} {a['event']} - another team has the house")
            self.queue.remove(a)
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
        if cur is None and (self.status or {}).get("status_name") == "playing":
            act = self.watch_due()
            if act:
                return act
        if cur is None and new_show_item and self.live:
            g = sorted(self.live.values(), key=lambda g: g.team.get("priority", 50))[0]
            return {"kind": BREAK, "name": self.prefix + BREAK, "team": g.team, "game": g, "event": "SCORE"}
        return None

    def send(self, act):
        if self.muted:                                   # second lock: the only place that inserts into the show
            return
        idle = (self.status or {}).get("status_name") not in ACTIVE
        # FPP idle (e.g. after the scheduled show ended): "Insert" would start it, but FPP's player still holds
        # the schedule's stop time and stops it again within a second (Dec 16, 23:39). "Start Playlist" clears
        # that stop time. While FPP plays, "Insert Playlist After Current" puts it between items as usual.
        cmd = {"command": "Start Playlist", "args": [act["name"], "false", "false"]} if idle else \
              {"command": "Insert Playlist After Current", "args": [act["name"], "-1", "-1", "false"]}
        try:
            self.out._req("POST", "/api/command", cmd)
        except Exception as e:                       # not handed over: keep it queued and try again shortly
            if act["kind"] not in ("gameday", "pregame"):     # pregame steps are recomputed every tick
                self.queue.insert(0, act)
            self.error(f"insert {act['name']} failed: {e!r}")
            return
        act["sent"], act["items_seen"] = time.time(), 0
        act["cut"] = self.wants_cut(act)
        cur = self.current
        if not idle and cur and cur.get("dur") and cur.get("t0"):
            act["expect_t0"] = cur["t0"] + cur["dur"]     # chained after one of ours: starts exactly when it ends
        self.pending = act
        self.last_insert = f"{time.strftime('%H:%M:%S')} {act['name']}"
        if act["kind"] == "pregame" and act["part"] == "kickoff":
            p = self.pregames.get(act["team"]["key"])
            if p:
                p["phase"] = "kicked"
        if act["kind"] == "pregame":
            p = self.pregames.get(act["team"]["key"])
            left = p["k"] - self.current_ends() if p else 0
            self.log(f"pregame: {act['name']} after the current item ({left:.1f} s from its end to kickoff)")
        elif act["kind"] != "gameday" or not self.current or self.current["kind"] != "gameday":
            how = "start now (FPP idle)" if idle else "insert after current"
            self.log(f"{how}: {act['name']} ({act['team']['key']} {act['event']})")

    def nonstop_party(self):
        """After a takeover team's win its party runs back to back until midnight, no other breaks (Taylor, Fiesta
        Bowl night). A game or countdown that owns the house still comes first."""
        if self.owners():
            return None
        for key, p in sorted(self.parties.items(), key=lambda kv: kv[1]["team"].get("priority", 50)):
            if self.is_nonstop(key):
                if not self.out.house_hours_now(self.current_ends() + 0.5):
                    return None                          # it would start after midnight: tonight's last one is playing
                base = f"{self.prefix}{p['team'].get('seq', key)}_win"
                self.queue.clear()
                self.last_party = time.time()
                name = base + "_b" if self.current and self.current["name"] == base else base
                return {"kind": "celebration", "name": name, "team": p["team"], "game": p["game"], "event": "WIN"}
        return None

    def wants_cut(self, act):
        return act["kind"] == "celebration" and act["team"].get("mode") == "takeover" \
            and act["team"]["key"] not in self.takeover_off

    def overrides_pending(self):
        """The next loop item is already in FPP's one 'next' slot: a celebration of ours simply takes the slot over."""
        if self.pending["kind"] not in ("gameday", BREAK):
            return False
        if any(self.wants_cut(a) for a in self.queue) or (not self.owners() and self.house_team()):
            self.pending = None
            return True
        return False

    def cut_loop(self, name):
        """FPP holds our celebration as 'next'; "Next Playlist Item" ends the game-day loop item now, and FPP swaps the
        celebration in (FPP 8.5 Playlist.cpp: NextItem stops the last lead-out item, Process() then takes the insert).
        Only ever skips the game-day loop: a song, a countdown or another celebration always finishes."""
        p, st = self.pending, self.status or {}
        if not p or not p.get("cut") or st.get("status_name") != "playing":
            return
        if not self.current or self.current["kind"] != "gameday" or name != self.current["name"]:
            return
        try:
            left = float(st.get("seconds_remaining", 0))
        except (TypeError, ValueError):
            return
        if left <= CUT_MIN_LEFT or time.time() - p["sent"] < 0.2:
            return
        p["cut"] = False                                 # once only
        self.log(f"cutting the loop short for {p['team']['key']} {p['event']} ({left:.0f} s saved)")
        self.out._req("POST", "/api/command", {"command": "Next Playlist Item", "args": []})

    def schedule_parties(self):
        if self.house_team():
            return                                       # other winners celebrate after our game, never during it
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
    def unkick(self, act):
        """A kickoff that FPP never played: count again (the next step will be the kickoff right away)."""
        if act.get("part") == "kickoff":
            p = self.pregames.get(act["team"]["key"])
            if p:
                p["phase"] = "count"

    def countdown_px(self, p, final10=None):
        g = p["game"]
        k = final10["t0"] + 10.0 if final10 else p["k"]     # last 10 s: locked to the house, not the clock
        now = time.time()
        left = k - now if p["phase"] == "count" or final10 else min(-1.0, k - now)
        return sa.countdown_frame(left, g.team["color"], g.team["abbr"], g.them_abbr, g.them_color, t=now)

    def owner_px(self):
        """Window for the team that owns the house: countdown / KICKOFF hold / live score (+ a scoring flash)."""
        g = self.owner_game()
        p = self.pregames.get(g.team["key"]) if g else None
        if p and p["game"].state == "pre":
            return self.countdown_px(p)
        if self.flash:
            frames, t0 = self.flash
            t = 0.0
            for f, hold in frames:
                if time.time() - t0 < t + hold:
                    return f
                t += hold
            self.flash = None
        return sa.frame(g)

    def draw_owner_window(self):
        px = self.owner_px()
        if px != getattr(self, "_owner_shown", None) or not self.out.overlay_on:
            self.out.push_frame(px)
            self.out.last_score_t = time.time()
            self._owner_shown = px

    def start_action(self, a):
        if a["kind"] == "pregame":
            self.log(f"pregame playing: {a['name']}")
        elif a["kind"] != "gameday":
            self.log(f"playing {a['kind']}: {a['team']['key']} {a['event']}")
        a["t0"] = time.time()
        if a.get("expect_t0") and abs(a["t0"] - a["expect_t0"]) < 1.0:
            a["t0"] = a["expect_t0"]                     # we noticed it a tick late; FPP started it on the boundary
        a["shown"] = None
        if a["kind"] == BREAK:
            a["frames"] = [] if a["event"] in ("SCORE", "FINAL", "WATCH") else window_celebration(a["game"], a["event"])
            if a.get("watch"):
                self.last_watch = a["t0"]
                for w in a["watch"]:
                    g = w["game"]
                    w["half_shown"] = w["half_shown"] or g.status_name == "STATUS_HALFTIME"
                    w["final_shown"] = w["final_shown"] or g.state == "post"
                self.log("playoff scores: " + " | ".join(w["game"].team["abbr"] + f" {w['game'].us_score}-{w['game'].them_score} "
                                                          + w["game"].them_abbr + f" ({w['game'].detail})" for w in a["watch"]))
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
        elif a["kind"] == "pregame":
            p = self.pregames.get(a["team"]["key"])
            if p and a.get("part") == "final10":
                px = self.countdown_px(p, final10=a)
            elif p and p["game"].state == "pre":
                px = self.countdown_px(p)
            else:
                px = sa.frame(a["game"] if not p else p["game"])
        elif a["kind"] == "gameday":
            px = self.owner_px() if self.owner_game() else sa.frame(a["game"])
        elif a.get("watch"):                             # playoff scores: each game WATCH_PER_GAME seconds
            i = min(int(el // WATCH_PER_GAME), len(a["watch"]) - 1)
            px = sa.frame(a["watch"][i]["game"])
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
        elif not handoff and not self.owners():
            self.log(f"{a['team']['key']}: takeover over - back to the show")
