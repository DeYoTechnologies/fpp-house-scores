"""FppOutput - puts the score on the window and fires celebrations, through FPP's own REST API.

Window score : PUT /api/overlays/model/<model>/data?autoEnable=Enabled   (raw RGB, 36x38, row-major from top-left)
               fallback for older FPP: fill black + PUT .../pixel for each lit pixel
Celebration  : if a playlist named "<prefix><sequence>" exists and we're inside house hours ->
               overlay off, POST /api/command "Insert Playlist Immediate" (pauses the show, plays, resumes),
               wait for it to finish, overlay back on with the new score.
               Otherwise a window-only celebration drawn on the overlay (so it works before the xLights
               celebration sequences exist).
Release      : after the final-score hold with no live games -> overlay Disabled, show gets the window back.
Standard library only.
"""
import json, time, urllib.request, urllib.error, urllib.parse
from datetime import datetime
import scoreboard_art as sa

DISABLED, ENABLED = 0, 1


class FppOutput:
    def __init__(self, cfg, log=print):
        self.cfg = cfg
        self.base = cfg.get("fpp_url", "http://127.0.0.1").rstrip("/")
        self.model = cfg.get("overlay_model", "Window-Matrix")
        self.prefix = cfg.get("playlist_prefix", "Sports - ")
        self.log = log
        self.last_score_t = 0
        self.overlay_on = False
        self.bulk_ok = None            # None = not tried yet
        self.last_frame = None
        self._playlists = (0, set())

    # ---------------------------------------------------------------- http
    def _req(self, method, path, body=None, ctype="application/json", timeout=8):
        url = self.base + path
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": ctype})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        try:
            return json.loads(raw or b"null")
        except ValueError:
            return raw.decode(errors="replace")

    def _model_path(self, tail=""):
        return f"/api/overlays/model/{urllib.parse.quote(self.model)}{tail}"

    def set_state(self, state):
        self._req("PUT", self._model_path("/state"), {"State": state})
        self.overlay_on = state != DISABLED
        if state == DISABLED:
            self.last_frame = None

    # ---------------------------------------------------------------- frames
    def push_frame(self, px):
        raw = bytes(c for row in px for p in row for c in p)
        if self.bulk_ok is not False:
            try:
                self._req("PUT", self._model_path("/data?autoEnable=Enabled"), raw, "application/octet-stream")
                self.bulk_ok = True
                self.overlay_on = True
                self.last_frame = px
                return
            except urllib.error.HTTPError as e:
                if e.code == 404 and self.bulk_ok is None:
                    # 404 = no such model OR an FPP too old for /data; tell them apart once
                    self._req("GET", self._model_path())          # raises if the model is missing
                    self.log("FPP has no bulk overlay endpoint - using per-pixel fallback")
                    self.bulk_ok = False
                else:
                    raise
        # fallback: older FPP - send only the pixels that changed since the last frame
        prev = self.last_frame if self.overlay_on else None
        if not self.overlay_on:
            self.set_state(ENABLED)
        if prev is None:
            self._req("PUT", self._model_path("/fill"), {"RGB": [0, 0, 0]})
            prev = [[(0, 0, 0)] * len(px[0]) for _ in px]
        for y, row in enumerate(px):
            for x, c in enumerate(row):
                if c != prev[y][x]:
                    self._req("PUT", self._model_path("/pixel"), {"X": x, "Y": y, "RGB": list(c)})
        self.last_frame = px

    # ---------------------------------------------------------------- engine interface
    def show_score(self, game):
        self.last_score_t = time.time()
        self.push_frame(sa.frame(game))

    def celebrate(self, game, sequence, event):
        name = self.prefix + sequence
        if self.house_hours_now() and name in self.playlists():
            self.log(f"celebration playlist '{name}' ({event})")
            self.set_state(DISABLED)                      # let the sequence have the window
            try:
                self._req("POST", "/api/command", {"command": "Insert Playlist Immediate",
                                                   "args": [name, "0", "0", "false"]})
                self.wait_playlist_done(name)
            finally:
                self.show_score(game)
        else:
            why = "outside house hours" if not self.house_hours_now() else f"no playlist '{name}' yet"
            self.log(f"window-only celebration for {event} ({why})")
            for px, hold in window_celebration(game, event):
                self.push_frame(px)
                time.sleep(hold)
            self.show_score(game)

    def idle(self):
        hold = 60 * float(self.cfg.get("final_hold_min", 30))
        if self.overlay_on and time.time() - self.last_score_t > hold:
            self.log("no live games - giving the window back to the show")
            self.set_state(DISABLED)

    # ---------------------------------------------------------------- helpers
    def playlists(self):
        t, names = self._playlists
        if time.time() - t > 300:
            try:
                got = self._req("GET", "/api/playlists")
                names = set(got if isinstance(got, list) else [])
            except Exception as e:
                self.log(f"could not list playlists: {e}")
            self._playlists = (time.time(), names)
        return names

    def wait_playlist_done(self, name, limit=90):
        t0 = time.time()
        time.sleep(1.5)
        while time.time() - t0 < limit:
            try:
                st = self._req("GET", "/api/fppd/status")
                cur = (st.get("current_playlist") or {}).get("playlist", "")
                if cur != name:
                    return
            except Exception:
                return
            time.sleep(1)

    def house_hours_now(self):
        a, b = self.cfg.get("house_hours", ["08:00", "00:00"])
        now = datetime.now().strftime("%H:%M")
        return a <= now < b if a <= b else (now >= a or now < b)


# -------------------------------------------------------------------- window-only celebrations
WORDS = {"TD": "TD", "FG": "FG", "WIN": "WIN", "RUN": "RUN", "TAKE_LEAD": "LEAD", "SAFETY_OR_2PT": "+2",
         "SCORE": "PTS", "GAME_START": "GO", "HALFTIME": "HALF", "END_PERIOD": "END"}

def window_celebration(game, event):
    """~4 s: team-color border pulses (2 per second, under the 3/s strobe limit) around a big word,
    then the new score. Returns [(frame, seconds)]."""
    tc = game.team["color"]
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
            w = sa.text_w(word, sa.F5) * 2 + 1
            tmp = [[sa.OFF] * 40 for _ in range(10)]
            sa.put_text(tmp, word, 0, 0, tc if not on else sa.GOLD, sa.F5)
            for yy in range(5):
                for xx in range(min(20, len(tmp[0]))):
                    if tmp[yy][xx] != sa.OFF:
                        for dx in (0, 1):
                            for dy in (0, 1):
                                X, Y = (sa.W - w) // 2 + xx * 2 + dx, 9 + yy * 2 + dy
                                if 0 <= X < sa.W:
                                    px[Y][X] = tmp[yy][xx]
            pts = f"{game.us_score}-{game.them_score}"
            sa.put_text(px, pts, (sa.W - sa.text_w(pts, sa.F5)) // 2, 24, sa.WHITE, sa.F5)
        frames.append((px, 0.5))
    return frames
