"""FppOutput - puts the score on the window and fires celebrations, through FPP's own REST API.

Window target : FPP builds the "Window-Matrix" overlay model from xLights, but for a custom model with skipped
                nodes it sizes the model by the number of grid cells (1368) instead of the highest node (1407), so
                the last nodes - the top row of Taylor's window - fall outside it. So the plugin adds its own
                linear overlay model "HouseScores-Window" over the window's full channel range to FPP's
                model-overlays.json (one FPPD restart needed) and maps each (x, y) to its node with the grid FPP
                reports for Window-Matrix. Until that model exists it draws on Window-Matrix (top row missed).
Writing       : PUT /api/overlays/model/<m>/data (newer FPP); FPP 8.x: PUT .../mmap then write fppd's shared buffer
                /dev/shm/FPP-Model-Overlay-Buffer-<m> (12-byte header w, h, flags; flags bit 0 = dirty);
                last resort: fill + PUT .../pixel for changed pixels.
Celebration   : playlist "<prefix><sequence>" (made from cfg celebrations, or one Taylor made) inside house hours ->
                overlay off, POST /api/command "Insert Playlist Immediate" (pauses the show, plays it, resumes),
                wait until its sequence is done, score back on. Otherwise a window-only celebration on the overlay.
Release       : after the final-score hold with no live games -> overlay Disabled, show gets the window back.
Standard library only.
"""
import json, mmap, os, re, struct, time, urllib.request, urllib.error, urllib.parse
from datetime import datetime
import scoreboard_art as sa

DISABLED, ENABLED = 0, 1
FULL_MODEL = "HouseScores-Window"
MODELS_JSON = "/home/fpp/media/config/model-overlays.json"


def parse_json(raw):
    """FPP's PHP API can put a BOM or warning text before the JSON - find the JSON itself."""
    txt = raw.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    try:
        return json.loads(txt or "null")
    except ValueError:
        m = re.search(r"[\[{]", txt)
        if m:
            try:
                return json.loads(txt[m.start():])
            except ValueError:
                pass
    return txt


class FppOutput:
    def __init__(self, cfg, log=print):
        self.cfg = cfg
        self.base = cfg.get("fpp_url", "http://127.0.0.1").rstrip("/")
        self.grid_model = cfg.get("overlay_model", "Window-Matrix")
        self.model = self.grid_model          # the overlay model we draw on
        self.prefix = cfg.get("playlist_prefix", "Sports - ")
        self.log = log
        self.last_score_t = 0
        self.overlay_on = False
        self.bulk_ok = None
        self.shm = None
        self.celebrations = cfg.get("celebrations", {})
        self._ensured = 0
        self.last_frame = None
        self._playlists = (0, set())
        self.node_of = None                   # (y, x) -> node number (1-based) when drawing on the full model
        self.local = self.base.startswith(("http://127.0.0.1", "http://localhost"))
        self._setup_done = False
        self.need_restart = False

    # ---------------------------------------------------------------- http
    # FPP's web server (Apache) only forwards /api/fppd, /api/command, /api/overlays and /api/models to fppd's own
    # web server on port 32322. When one forwarded request fails, Apache answers 503 to EVERY forwarded request for
    # about a minute - that is what broke the first real test (Dec 16). On the FPP box we talk to fppd directly.
    FPPD_DIRECT = ("/api/fppd/", "/api/command", "/api/overlays/", "/api/models")

    def _req(self, method, path, body=None, ctype="application/json", timeout=8):
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        headers = {"Content-Type": ctype} if data is not None else {}
        urls = [self.base + path]
        if self.local and path.startswith(self.FPPD_DIRECT):
            urls.insert(0, "http://127.0.0.1:32322" + path[4:])
        last = None
        for attempt in range(2):
            for url in urls:
                try:
                    req = urllib.request.Request(url, data=data, method=method, headers=headers)
                    with urllib.request.urlopen(req, timeout=timeout) as r:
                        return parse_json(r.read())
                except urllib.error.HTTPError as e:
                    if e.code not in (502, 503, 504):
                        raise                          # a real answer (404 etc.) - callers handle it
                    last = e
                except (urllib.error.URLError, OSError) as e:
                    last = e
            time.sleep(0.5)
        raise last

    def _model_path(self, tail="", model=None):
        return f"/api/overlays/model/{urllib.parse.quote(model or self.model)}{tail}"

    # ---------------------------------------------------------------- whole-window model
    def setup(self):
        """Pick the overlay model that covers the whole window (see module doc)."""
        if self._setup_done or time.time() < getattr(self, "_setup_retry_at", 0):
            return
        self._setup_done = True
        try:
            models = self._req("GET", "/api/overlays/models")
            by = {m.get("Name"): m for m in models} if isinstance(models, list) else {}
            wm = by.get(self.grid_model)
            if not wm or not wm.get("data"):
                return                         # plain matrix model: draw on it directly
            grid = [[c.strip() for c in row.split(",")] for row in wm["data"].split(";")]
            node_of = {(y, x): int(v) for y, row in enumerate(grid) for x, v in enumerate(row) if v}
            nodes = max(node_of.values())
            per = int(wm.get("ChannelCountPerNode", 3))
            if nodes * per <= int(wm.get("ChannelCount", 0)):
                return                         # FPP's model already covers every node
            full = by.get(FULL_MODEL)
            if full and int(full.get("ChannelCount", 0)) >= nodes * per:
                self.model, self.node_of = FULL_MODEL, node_of
                self.full_nodes, self.per = nodes, per
                self.log(f"drawing on {FULL_MODEL} ({nodes} nodes - whole window)")
                return
            missing = sorted({y for (y, x), n in node_of.items() if n * per > int(wm.get("ChannelCount", 0))})
            self.log(f"{self.grid_model} in FPP covers {int(wm['ChannelCount']) // per} of {nodes} nodes "
                     f"(rows {missing} left out)")
            if self.local and os.access(os.path.dirname(MODELS_JSON), os.W_OK):
                self.add_full_model(wm, nodes, per)
        except Exception as e:
            # fppd still starting (503 right after a restart): draw on the grid model for now, look again in 30 s
            self.log(f"overlay setup: {e!r} - drawing on {self.grid_model} for now, trying again in 30 s")
            self._setup_done, self._setup_retry_at = False, time.time() + 30

    def add_full_model(self, wm, nodes, per):
        try:
            with open(MODELS_JSON) as f:
                root = json.load(f)
        except (OSError, ValueError):
            root = {"models": []}
        if any(m.get("Name") == FULL_MODEL for m in root.get("models", [])):
            self.log(f"{FULL_MODEL} is defined - restart FPPD once to load it")
            return
        root.setdefault("models", []).append({
            "Name": FULL_MODEL, "Type": "Channel", "StartChannel": int(wm["StartChannel"]),
            "ChannelCount": nodes * per, "ChannelCountPerNode": per, "Orientation": "horizontal",
            "StartCorner": "TL", "StringCount": 1, "StrandsPerString": 1})
        with open(MODELS_JSON + ".tmp", "w") as f:
            json.dump(root, f, indent=4)
        os.replace(MODELS_JSON + ".tmp", MODELS_JSON)
        try:
            self._req("PUT", "/api/settings/restartFlag", b"1", "text/plain")
        except Exception:
            pass
        self.need_restart = True
        self.log(f"added overlay model {FULL_MODEL} ({nodes} nodes from channel {wm['StartChannel']}) - "
                 f"FPPD will be restarted the next time nothing is playing (or restart it yourself)")

    def to_raw(self, px):
        if not self.node_of:
            return bytes(c for row in px for p in row for c in p)
        buf = bytearray(self.full_nodes * self.per)
        for (y, x), n in self.node_of.items():
            if y < len(px) and x < len(px[0]):
                i = (n - 1) * self.per
                buf[i:i + 3] = bytes(px[y][x])
        return bytes(buf)

    def set_state(self, state):
        self._req("PUT", self._model_path("/state"), {"State": state})
        self.overlay_on = state != DISABLED
        if state == DISABLED:
            self.last_frame = None

    # ---------------------------------------------------------------- frames
    def push_frame(self, px):
        self.setup()
        raw = self.to_raw(px)
        if self.bulk_ok is not False:
            try:
                self._req("PUT", self._model_path("/data?autoEnable=Enabled"), raw, "application/octet-stream")
                self.bulk_ok = True
                self.overlay_on = True
                self.last_frame = px
                return
            except urllib.error.HTTPError as e:
                if self.bulk_ok is None:
                    self._req("GET", self._model_path())          # raises if the model is missing
                    self.log(f"FPP has no bulk overlay endpoint ({e.code}) - using the shared overlay buffer")
                    self.bulk_ok = False
                else:
                    raise
        if self.shm is None and self.local:
            try:
                self._req("PUT", self._model_path("/mmap"))
                f = open(f"/dev/shm/FPP-Model-Overlay-Buffer-{self.model}", "r+b")
                self.shm = mmap.mmap(f.fileno(), 0)
                f.close()
                w, h = struct.unpack_from("<II", self.shm, 0)
                self.log(f"writing {self.model} through its shared buffer ({w}x{h})")
            except Exception as e:
                self.log(f"shared overlay buffer not available ({e!r}, uid {os.getuid()}) - using per-pixel fallback")
                self.shm = False
        if self.shm:
            if not self.overlay_on:
                self.set_state(ENABLED)
            self.shm[12:12 + len(raw)] = raw
            flags, = struct.unpack_from("<I", self.shm, 8)
            struct.pack_into("<I", self.shm, 8, flags | 1)        # dirty -> fppd flushes it on its next frame
            self.last_frame = px
            return
        prev = self.last_frame if self.overlay_on else None      # last resort: changed pixels only
        if not self.overlay_on:
            self.set_state(ENABLED)
        if prev is None:
            self._req("PUT", self._model_path("/fill"), {"RGB": [0, 0, 0]})
            prev = [[(0, 0, 0)] * len(px[0]) for _ in px]
        for y, row in enumerate(px):
            for x, c in enumerate(row):
                if c != prev[y][x]:
                    if self.node_of:
                        n = self.node_of.get((y, x))
                        if n:
                            self._req("PUT", self._model_path("/pixel"), {"X": n - 1, "Y": 0, "RGB": list(c)})
                    else:
                        self._req("PUT", self._model_path("/pixel"), {"X": x, "Y": y, "RGB": list(c)})
        self.last_frame = px

    # ---------------------------------------------------------------- engine interface
    def show_score(self, game):
        self.last_score_t = time.time()
        self.push_frame(sa.frame(game))

    def celebrate(self, game, sequence, event):
        name = self.prefix + sequence
        in_hours = self.house_hours_now()
        known = name in self.playlists() or sequence in self.celebrations
        if in_hours and known:
            self.log(f"celebration playlist '{name}' ({event})")
            self.set_state(DISABLED)                      # let the sequence have the window
            try:
                r = self._req("POST", "/api/command", {"command": "Insert Playlist Immediate",
                                                       "args": [name, "0", "0", "false"]})
                self.log(f"  FPP: {str(r)[:120]}")
                self.wait_celebration(name)
            finally:
                self.show_score(game)
        else:
            why = "outside house hours" if not in_hours else f"no playlist '{name}' (have: {sorted(self.playlists())})"
            self.log(f"window-only celebration for {event} ({why})")
            for px, hold in window_celebration(game, event):
                self.push_frame(px)
                time.sleep(hold)
            self.show_score(game)

    def idle(self):
        if self.need_restart:          # load the whole-window overlay model, but never in the middle of the show
            try:
                st = self._req("GET", "/api/fppd/status")
                if isinstance(st, dict) and st.get("status_name") == "idle":
                    self.log("restarting FPPD (nothing playing) to load the whole-window overlay model")
                    self._req("GET", "/api/system/fppd/restart")
                    self.need_restart, self._setup_done, self.shm, self.bulk_ok = False, False, None, None
                    time.sleep(20)
                    self.setup()
            except Exception as e:
                self.log(f"FPPD restart check: {e!r}")
        self.playlists()               # keeps the celebration playlists in place even between games
        hold = 60 * float(self.cfg.get("final_hold_min", 30))
        if self.overlay_on and time.time() - self.last_score_t > hold:
            self.log("no live games - giving the window back to the show")
            self.set_state(DISABLED)

    # ---------------------------------------------------------------- helpers
    # Every sports playlist holds its one item in the LEAD-OUT section (empty main playlist). FPP treats a
    # lead-out's last item as "stopping", so when we insert the next sports playlist while one of ours plays,
    # FPP swaps it in flat (no nesting) - that's how the game-day loop chains item after item - and when nothing
    # is inserted FPP goes back to the show's next item.
    def _ensure_playlist(self, name, entry, desc):
        try:
            cur = self._req("GET", "/api/playlist/" + urllib.parse.quote(name))
            if isinstance(cur, dict) and not cur.get("mainPlaylist") and cur.get("leadOut"):
                have = cur["leadOut"][0]
                if all(str(have.get(k)) == str(v) for k, v in entry.items()
                       if k in ("type", "duration", "sequenceName", "mediaName")):
                    return False
        except urllib.error.HTTPError:
            pass
        body = {"name": name, "version": 3, "repeat": 0, "loopCount": 0, "empty": False, "desc": desc,
                "leadIn": [], "mainPlaylist": [], "leadOut": [dict(entry, enabled=1, playOnce=0)],
                "playlistInfo": {"total_duration": entry.get("duration", 0), "total_items": 1}}
        self._req("POST", "/api/playlist/" + urllib.parse.quote(name), body)
        self._playlists = (0, set())
        what = entry.get('sequenceName') or str(entry.get('duration')) + ' s pause'
        self.log(f"playlist '{name}' -> {what}" + (f" + {entry['mediaName']}" if entry.get("mediaName") else ""))
        return True

    def ensure_break_playlist(self, seconds):
        """'Sports - break' (+ '_b' twin so two breaks in a row are told apart): one pause item - house dark,
        the window shows the scoreboard."""
        for n in ("break", "break_b"):
            self._ensure_playlist(self.prefix + n, {"type": "pause", "duration": seconds}, "House Scores score break")

    def playlist_seq(self, name):
        try:
            cur = self._req("GET", "/api/playlist/" + urllib.parse.quote(name))
            items = (cur.get("leadOut") or []) if isinstance(cur, dict) and not cur.get("mainPlaylist") else []
            return items[0].get("sequenceName") if items else None
        except urllib.error.HTTPError:
            return None

    def ensure_playlists(self):
        """'Sports - <key>' playlists from cfg['celebrations'] = {key: 'Some Seq.fseq'}; game-day loops
        (<team>_gameday) also get a '_b' twin so back-to-back loop items have different names."""
        for key, fseq in self.celebrations.items():
            # a celebration with sound: {"seq": "X.fseq", "media": "Song.mp3"} -> a sequence+media item
            entry = {"type": "both", "sequenceName": fseq["seq"], "mediaName": fseq["media"]} \
                if isinstance(fseq, dict) and fseq.get("media") else \
                {"type": "sequence", "sequenceName": fseq["seq"] if isinstance(fseq, dict) else fseq}
            twins = key.endswith(("_gameday", "_pregame", "_bridge", "_win"))   # loop items get a "_b" twin
            for k in ([key, key + "_b"] if twins else [key]):
                try:
                    self._ensure_playlist(self.prefix + k, dict(entry), "House Scores celebration")
                except Exception as e:
                    self.log(f"could not write playlist '{self.prefix + k}': {e}")
        self._playlists = (0, set())

    def playlists(self):
        if time.time() - self._ensured > 600:
            self._ensured = time.time()
            self.ensure_playlists()
        t, names = self._playlists
        if time.time() - t > 300:
            try:
                got = self._req("GET", "/api/playlists")
                if isinstance(got, list):
                    names = set(got)
                else:
                    self.log(f"unexpected playlist list from FPP: {str(got)[:150]!r}")
            except Exception as e:
                self.log(f"could not list playlists: {e}")
            self._playlists = (time.time(), names)
        return names

    def wait_celebration(self, name, limit=180):
        """Wait while the celebration's sequence plays (FPP reports the playing sequence, not the inserted playlist)."""
        fseq = self.celebrations.get(name[len(self.prefix):]) or self.playlist_seq(name) or ""
        if isinstance(fseq, dict):
            fseq = fseq.get("seq", "")
        t0, seen = time.time(), False
        time.sleep(1.0)
        while time.time() - t0 < limit:
            try:
                st = self._req("GET", "/api/fppd/status")
                cur = st.get("current_sequence", "") if isinstance(st, dict) else ""
                if cur == fseq:
                    seen = True
                elif seen or time.time() - t0 > 8:     # finished, or never started
                    if not seen:
                        self.log(f"  celebration sequence {fseq!r} never showed as playing (FPP shows {cur!r})")
                    return
            except Exception:
                return
            time.sleep(0.5)

    def house_hours_now(self, ts=None):
        a, b = self.cfg.get("house_hours", ["08:00", "00:00"])
        now = (datetime.fromtimestamp(ts) if ts else datetime.now()).strftime("%H:%M")
        return a <= now < b if a <= b else (now >= a or now < b)


# -------------------------------------------------------------------- window-only celebrations
WORDS = {"TD": "TD", "FG": "FG", "WIN": "WIN", "RUN": "RUN", "TAKE_LEAD": "LEAD", "SAFETY_OR_2PT": "+2", "TWO_PT": "+2", "PAT": "+1",
         "SCORE": "PTS", "GAME_START": "GO", "HALFTIME": "HALF", "END_PERIOD": "END"}

def _big5(px, s, y, color):
    """F5 text at 2x (10 px tall), centered."""
    tmp = [[sa.OFF] * 40 for _ in range(5)]
    sa.put_text(tmp, s, 0, 0, color, sa.F5)
    w = sa.text_w(s, sa.F5) * 2
    x0 = (sa.W - w) // 2
    for yy in range(5):
        for xx in range(40):
            if tmp[yy][xx] != sa.OFF:
                for dx in (0, 1):
                    for dy in (0, 1):
                        X, Y = x0 + xx * 2 + dx, y + yy * 2 + dy
                        if 0 <= X < sa.W and 0 <= Y < sa.H:
                            px[Y][X] = tmp[yy][xx]


def window_celebration(game, event):
    """~4 s: team-color border pulses (2 per second, under the 3/s strobe limit) around a big word (WIN, TD...),
    the score (that team's first) and WHO it is for, big at the bottom (Taylor, Dec 20: with several teams on one
    night a bare 'WIN 105-74' didn't say who won). Returns [(frame, seconds)]."""
    tc = game.team["color"]
    name = game.team["abbr"][:5]
    if sa.text_w(name, sa.F5) * 2 > sa.W - 4:          # too wide at 2x (5-letter abbr): first 4 letters
        name = name[:4]
    word = WORDS.get(event, "")
    frames = []
    for i in range(6 if event in ("TD", "WIN") else 3):
        px = [[sa.OFF] * sa.W for _ in range(sa.H)]
        on = i % 2 == 0
        for x in range(sa.W):
            for y in (0, 1, sa.H - 2, sa.H - 1):
                px[y][x] = tc if on else sa.OFF
        for y in range(sa.H):
            for x in (0, 1, sa.W - 2, sa.W - 1):
                px[y][x] = tc if on else sa.OFF
        if word:
            _big5(px, word, 4, sa.text_color(tc) if not on else sa.GOLD)
            pts = f"{game.us_score}-{game.them_score}"
            sa.put_text(px, pts, (sa.W - sa.text_w(pts, sa.F5)) // 2, 17, sa.WHITE, sa.F5)
            _big5(px, name, 25, sa.text_color(tc))
        frames.append((px, 0.5))
    return frames
