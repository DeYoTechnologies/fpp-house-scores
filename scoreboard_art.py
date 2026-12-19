"""36x38 window scoreboard, drawn on the grid (stdlib only - runs on FPP).

frame(game) -> list of 38 rows x 36 (r,g,b). Layout:
  y1      team-color stripe
  y3-9    OUR abbr (3x5) + score (4x7 digits, approved F7 font from the birthday build)
  y12-18  THEIR abbr + score
  y21     divider
  y24-28  period + clock (gold)   e.g. "Q3 8:42", "2H 11:20", "HALF", "FINAL"
  y31-37  sport icon (football / basketball); possession arrow for football
"""
W, H = 36, 38
OFF = (0, 0, 0); WHITE = (255, 255, 255); GOLD = (255, 200, 0); SNOW = (150, 190, 255)
BALL = (210, 110, 30); BBALL = (255, 120, 0)

F7 = {  # digits from examples/bday_art.py (approved)
 "0": [".##.", "#..#", "#..#", "#..#", "#..#", "#..#", ".##."],
 "1": [".#.", "##.", ".#.", ".#.", ".#.", ".#.", "###"],
 "2": [".##.", "#..#", "...#", "..#.", ".#..", "#...", "####"],
 "3": ["###.", "...#", "...#", ".##.", "...#", "...#", "###."],
 "4": ["#..#", "#..#", "#..#", "####", "...#", "...#", "...#"],
 "5": ["####", "#...", "###.", "...#", "...#", "#..#", ".##."],
 "6": [".##.", "#...", "#...", "###.", "#..#", "#..#", ".##."],
 "7": ["####", "...#", "..#.", "..#.", ".#..", ".#..", ".#.."],
 "8": [".##.", "#..#", "#..#", ".##.", "#..#", "#..#", ".##."],
 "9": [".##.", "#..#", "#..#", ".###", "...#", "...#", ".##."],
}
_F5 = """A .#. #.# ### #.# #.#|B ##. #.# ##. #.# ##.|C .## #.. #.. #.. .##|D ##. #.# #.# #.# ##.|E ### #.. ##. #.. ###
F ### #.. ##. #.. #..|G .## #.. #.# #.# .##|H #.# #.# ### #.# #.#|I ### .#. .#. .#. ###|J ..# ..# ..# #.# .#.
K #.# #.# ##. #.# #.#|L #.. #.. #.. #.. ###|M #.# ### ### #.# #.#|N ##. #.# #.# #.# #.#|O ### #.# #.# #.# ###
P ##. #.# ##. #.. #..|Q ### #.# #.# ##. .##|R ##. #.# ##. #.# #.#|S .## #.. .#. ..# ##.|T ### .#. .#. .#. .#.
U #.# #.# #.# #.# ###|V #.# #.# #.# #.# .#.|W #.# #.# ### ### #.#|X #.# #.# .#. #.# #.#|Y #.# #.# .#. .#. .#.
Z ### ..# .#. #.. ###|0 ### #.# #.# #.# ###|1 .#. ##. .#. .#. ###|2 ##. ..# .#. #.. ###|3 ### ..# .## ..# ###
4 #.# #.# ### ..# ..#|5 ### #.. ##. ..# ##.|6 .## #.. ### #.# ###|7 ### ..# .#. .#. .#.|8 ### #.# ### #.# ###
9 ### #.# ### ..# ##.|: . # . # .|' # # . . .|- ... ... ### ... ...|& .#. #.. .## #.# .##"""
F5 = {}
for chunk in _F5.replace("\n", "|").split("|"):
    k, *rows = chunk.strip().split(" ")
    F5[k] = rows
F5[" "] = ["."] * 5

def text_w(s, font, gap=1):
    return sum(len(font[c][0]) for c in s) + gap * (len(s) - 1) if s else 0

def put_text(px, s, x, y, color, font, gap=1):
    for ch in s:
        g = font.get(ch) or font.get(" ") or F5[" "]
        for dy, row in enumerate(g):
            for dx, b in enumerate(row):
                if b == "#" and 0 <= x + dx < W and 0 <= y + dy < H:
                    px[y + dy][x + dx] = color
        x += len(g[0]) + gap

FOOTBALL = ["...#####...", ".###W#W###.", "###WWWWW###", ".###W#W###.", "...#####..."]
SOCCER = ["..###..", ".#####.", "##.#.##", "###.###", "##.#.##", ".#####.", "..###.."]
BASKETBALL = ["..#.#..", ".##.##.", "###.###", ".......", "###.###", ".##.##.", "..#.#.."]

def icon(px, rows, x0, y0, color):
    for dy, row in enumerate(rows):
        for dx, b in enumerate(row):
            if b == "#":
                px[y0 + dy][x0 + dx] = color
            elif b == "W":
                px[y0 + dy][x0 + dx] = WHITE

ORD = ["1ST", "2ND", "3RD", "4TH"]

def period_text(g):
    kind, periods = g.team["kind"], g.team.get("periods", 4)
    if g.state == "pre":
        return "SOON"
    if g.state == "post":
        return "FINAL" if g.period <= periods else "F OT"
    if g.is_halftime():
        return "HALF"
    if kind == "soccer":
        p = f"{g.period}H" if g.period <= 2 else ("ET" if g.period <= 4 else "PENS")
        clock = (g.clock or "").replace(" ", "")[:5]
        return f"{p} {clock}".strip() if p != "PENS" else p
    if periods == 4:
        p = ORD[g.period - 1] if 1 <= g.period <= 4 else "OT"
    else:
        p = f"{g.period}H" if g.period <= 2 else "OT"
    if g.is_period_break():
        return f"END {p}"
    clock = (g.clock or "").split(".")[0]
    return f"{p} {clock}".strip()

def text_color(c):
    m = max(c) or 1
    return tuple(int(round(v * 255 / m)) for v in c) if m < 230 else tuple(c)


def frame(g):
    px = [[OFF] * W for _ in range(H)]
    tc = g.team["color"]
    for x in range(2, 34):
        px[1][x] = tc
    # team names: lift dark team colors (maroon, navy) to full strength so the letters read on the window
    rows = [(g.team["abbr"], text_color(tc), g.us_score, 3), (g.them_abbr, text_color(g.them_color), g.them_score, 12)]
    for abbr, col, score, y in rows:
        put_text(px, abbr[:5], 1, y + 1, col, F5)
        s = str(score)
        put_text(px, s, W - 1 - text_w(s, F7), y, WHITE, F7)
    for x in range(4, 32):
        px[21][x] = tuple(c // 3 for c in tc)      # dim divider (~33%: still above the LED 'off' floor)
    pt = period_text(g)
    put_text(px, pt, (W - text_w(pt, F5)) // 2, 24, GOLD, F5)
    if g.team["kind"] == "football":
        icon(px, FOOTBALL, (W - 11) // 2, 32, BALL)
        if g.possession_us is not None and g.state == "in":      # small arrow beside the team that has the ball
            y = 5 if g.possession_us else 14
            for dy, row in enumerate(["#.", "##", "#."]):
                for dx, b in enumerate(row):
                    if b == "#":
                        px[y + dy][22 + dx] = GOLD
    elif g.team["kind"] == "soccer":
        icon(px, SOCCER, (W - 7) // 2, 31, WHITE)
    else:
        icon(px, BASKETBALL, (W - 7) // 2, 31, BBALL)
    return px


# ------------------------------------------------------------------ pregame countdown (Utah takeover, T-30 min)
def _blank():
    return [[OFF] * W for _ in range(H)]


def _dim(c, k):
    return tuple(int(round(v * k)) for v in c)


def _big(px, s, y, color, scale=2):
    """F7 digits drawn at 2x (14 px tall)."""
    w = sum(len(F7[c][0]) * scale for c in s) + scale * (len(s) - 1)
    x = (W - w) // 2
    for ch in s:
        g = F7[ch]
        for dy, row in enumerate(g):
            for dx, b in enumerate(row):
                if b == "#":
                    for sy in range(scale):
                        for sx in range(scale):
                            yy, xx = y + dy * scale + sy, x + dx * scale + sx
                            if 0 <= xx < W and 0 <= yy < H:
                                px[yy][xx] = color
        x += len(g[0]) * scale + scale


def _clock(px, secs, y, color):
    """MM:SS in F7 digits with a 2-dot colon."""
    m, s = divmod(int(secs), 60)
    a, b = f"{m}", f"{s:02d}"
    w = text_w(a, F7) + 4 + text_w(b, F7)
    x = (W - w) // 2
    put_text(px, a, x, y, color, F7)
    x += text_w(a, F7) + 1
    px[y + 2][x] = color; px[y + 4][x] = color
    put_text(px, b, x + 3, y, color, F7)


def _border(px, frac, color):
    """Border around the window that drains clockwise from the top-left as frac goes 1 -> 0."""
    path = [(x, 0) for x in range(W)] + [(W - 1, y) for y in range(1, H)] + \
           [(x, H - 1) for x in range(W - 2, -1, -1)] + [(0, y) for y in range(H - 2, 0, -1)]
    n = int(round(len(path) * max(0.0, min(1.0, frac))))
    for x, y in path[len(path) - n:]:
        px[y][x] = color


def countdown_frame(secs_left, team_color, us_abbr, them_abbr, them_color, t=0.0):
    """Window during the pregame: secs_left until the SCHEDULED kickoff; t = wall-clock seconds (for blinking).
    secs_left <= 0: held 'KICKOFF' look until ESPN says the game is on (then the live scoreboard takes over)."""
    px = _blank()
    tc = text_color(team_color)
    if secs_left > 60:
        put_text(px, us_abbr, (W - text_w(us_abbr, F5)) // 2, 2, tc, F5)
        vs = f"VS {them_abbr}"
        put_text(px, vs, (W - text_w(vs, F5)) // 2, 9, _dim(text_color(them_color), 0.8), F5)
        put_text(px, "KICKOFF", (W - text_w("KICKOFF", F5)) // 2, 17, GOLD, F5)
        _clock(px, secs_left, 24, WHITE)
        mins = min(30, int((secs_left + 59) // 60))     # a red bar: one pixel per minute left
        for x in range(3, 3 + mins):
            px[34][x] = _dim(tc, 0.7)
    elif secs_left > 10:
        put_text(px, "KICKOFF", (W - text_w("KICKOFF", F5)) // 2, 3, GOLD, F5)
        _big(px, str(int(secs_left)), 13, tc)
        put_text(px, "GO UTES" if us_abbr == "UTAH" else f"GO {us_abbr}", (W - text_w("GO UTES" if us_abbr == "UTAH" else f"GO {us_abbr}", F5)) // 2, 31, WHITE, F5)
    elif secs_left > 0:
        n = int(secs_left) + (1 if secs_left % 1 else 0)          # 10 .. 1
        _border(px, secs_left - (n - 1), tc)
        _big(px, str(n), 12, WHITE)
    else:
        on = int(t * 2) % 2 == 0                                 # 'KICKOFF' blinks twice a second
        put_text(px, "KICKOFF", (W - text_w("KICKOFF", F5)) // 2, 8, tc if on else WHITE, F5)
        icon(px, FOOTBALL, (W - len(FOOTBALL[0])) // 2, 17, BALL)
        go = "GO UTES" if us_abbr == "UTAH" else f"GO {us_abbr}"
        put_text(px, go, (W - text_w(go, F5)) // 2, 26, WHITE if on else tc, F5)
    return px
