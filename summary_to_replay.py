"""Turn a finished ESPN game (summary endpoint) into the poll-by-poll snapshots the engine would have seen live.
Football: one snapshot per scoring play + quarter breaks + halftime + final (timed from the game clock).
Basketball: plays sampled every 15 s of real time (play wallclock), like the live 15 s poll, + halftime + final.

    python3 summary_to_replay.py SUMMARY.json TEAM_KEY OUT.jsonl
"""
import json, sys
from datetime import datetime

def snap(gid, comps, us_score_by_id, period, clock, name, detail, state):
    cs = []
    for c in comps:
        cs.append({"id": c["id"], "homeAway": c["homeAway"], "score": str(us_score_by_id[c["id"]]),
                   "winner": bool(c.get("winner")) if state == "post" else False,
                   "team": {"id": c["id"], "abbreviation": c["team"]["abbreviation"], "color": c["team"].get("color", "")}})
    return {"id": gid, "date": "", "competitions": [{"competitors": cs}],
            "status": {"period": period, "displayClock": clock,
                       "type": {"state": state, "name": name, "shortDetail": detail, "completed": state == "post"}}}

def convert(summary, team_key):
    comp = summary["header"]["competitions"][0]
    comps = comp["competitors"]
    gid = summary["header"]["id"]
    home = [c["id"] for c in comps if c["homeAway"] == "home"][0]
    away = [c["id"] for c in comps if c["homeAway"] == "away"][0]
    rows, t = [], 0.0
    def add(sc, period, clock, name, detail, state, at):
        rows.append({"t": at, "team": team_key, "event": snap(gid, comps, sc, period, clock, name, detail, state)})
    zero = {home: 0, away: 0}
    add(zero, 0, "0:00", "STATUS_SCHEDULED", "", "pre", 0)
    add(zero, 1, "", "STATUS_IN_PROGRESS", "", "in", 60)
    if "scoringPlays" in summary and summary["header"]["competitions"][0].get("competitors") and \
            "football" in json.dumps(summary["header"].get("league", {})).lower() or "drives" in summary:
        per_len, real = 900, 3.4                   # 15 min quarters, ~3.4 real s per game s
        last_p, sc = 1, dict(zero)
        def gt(p, clk):
            m, s = (clk or "0:00").split(":")
            return 60 + ((p - 1) * per_len + per_len - (int(m) * 60 + float(s))) * real
        for p_ in summary["scoringPlays"]:
            p = p_["period"]["number"]
            while last_p < p:
                end_t = gt(last_p, "0:00")
                add(sc, last_p, "0:00", "STATUS_HALFTIME" if last_p == 2 else "STATUS_END_PERIOD",
                    "Halftime" if last_p == 2 else f"End of Q{last_p}", "in", end_t)
                last_p += 1
            sc = {home: p_["homeScore"], away: p_["awayScore"]}
            add(sc, p, p_["clock"]["displayValue"], "STATUS_IN_PROGRESS", "", "in", gt(p, p_["clock"]["displayValue"]))
        add(sc, last_p, "0:00", "STATUS_FINAL", "Final", "post", gt(last_p, "0:00") + 30)
    else:
        plays = [p for p in summary["plays"] if p.get("wallclock")]
        t0 = datetime.fromisoformat(plays[0]["wallclock"].replace("Z", "+00:00")).timestamp()
        last_poll, last_p, sc, cur = 0, 1, dict(zero), None
        for p in plays:
            w = datetime.fromisoformat(p["wallclock"].replace("Z", "+00:00")).timestamp() - t0 + 60
            per = p["period"]["number"]
            if per != last_p:
                add(sc, last_p, "0:00", "STATUS_HALFTIME" if last_p == 1 else "STATUS_END_PERIOD",
                    "Halftime" if last_p == 1 else "End of 2nd Half", "in", last_poll + 15)
                last_p = per
            sc = {home: p["homeScore"], away: p["awayScore"]}
            cur = (per, p["clock"]["displayValue"])
            if w - last_poll >= 15:
                last_poll = w
                add(sc, per, cur[1], "STATUS_IN_PROGRESS", "", "in", w)
        add(sc, last_p, "0:00", "STATUS_FINAL", "Final", "post", last_poll + 30)
    return rows

if __name__ == "__main__":
    s = json.load(open(sys.argv[1]))
    rows = convert(s, sys.argv[2])
    with open(sys.argv[3], "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print(sys.argv[3], len(rows), "snapshots")
