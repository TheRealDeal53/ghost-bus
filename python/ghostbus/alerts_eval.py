"""How often are ghost warnings and commute alerts right? Replays the raw archive through the live site's own code.

Every archived snapshot goes through deploy/vercel/api/index.py unchanged, so this scores the rules riders get.

ghosts   Each trip the site would have called a likely ghost, against what happened next: did a bus report from that
         trip afterwards? Only trips we can follow to their scheduled end count.
alerts   One imaginary commuter per scheduled trip, at a random stop of it, checked every 4 minutes from 20 minutes
         before the timetable time, exactly as the alert job does. The first alert is compared with when the bus
         really reached that stop (the agency's recorded arrival, or our map-matched GPS where that is missing).

What the data cannot show: a bus that ran with a dead GPS unit looks the same as one that never ran.
A model is only scored on days it was not trained on: 2026-12-14 uses one trained on Dec 1-2 (--early makes it),
2026-12-26 the production model.

  python -m ghostbus.alerts_eval --early      train the Dec 1-2 model (needs xgboost, ~2 min)
  python -m ghostbus.alerts_eval              -> data/eval/alerts_metrics.json
  python -m ghostbus.alerts_eval --rules      the first ghost rule against today's, same days (~1 min) -> data/eval/ghost_rules.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
import types
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from . import DATA, ROOT
from . import commute as cw
from .nowcast import origin, parse
from .nowcast_data import OUT, gps_arrivals
from .realtime import archive_snapshots, load_snapshot

EARLY = OUT / "early_model.npz"
RESULTS = DATA / "eval" / "alerts_metrics.json"
RULES = DATA / "eval" / "ghost_rules.json"
DAYS = {"20261201": None, "20261202": None, "20261214": EARLY, "20261226": DATA / "models" / "nowcast.npz"}  # None: ghosts only
MAX_GAP_S, CHUNK = 180, 40
RIGHT = {"late": lambda late: late >= 180, "early": lambda late: late <= -60, "missing": lambda late: late is None or late >= 600, "canceled": lambda late: late is None,
         "not_left": lambda late: late is None or late >= 180}
_api = None


def first_rule(u, s, b_on, now, veh, active, start, end) -> str:
    """The rule the site started with (commit cbbf7f2), kept to measure what replacing it changed."""
    if u["canceled"]:
        return "canceled"
    if b_on is not None:
        return "tracked"
    if start is None or now < start + 600:
        return "upcoming"
    asg = veh.get(u["vehicle"]) if u["vehicle"] else None
    if asg is not None and asg["trip"] and asg["trip"] != u["trip"] and now - asg["ts"] < 600:
        return "late_start"
    return "likely_ghost" if now <= end + 300 else "ended"


def site(model):
    """The live site's module, on a clock and a feed we control."""
    global _api
    if _api is None:
        sys.path.insert(0, str(ROOT / "deploy" / "vercel" / "api"))
        import index
        _api = index
        if os.environ.get("GHOST_RULE") == "first":
            index.trip_status = first_rule
        if model:
            from .nowcast_train import load_model
            index.MODEL = load_model(model)
    return _api


def commutes(P, day, a, b, seed=7) -> list[tuple]:
    """(scheduled time, trip, stop's place): one random stop of every trip due in the window."""
    on, rng, out = P.services(day), random.Random(seed), []
    for tid in sorted(P.ix):
        t = P.trip(tid)
        if on[t.svc] and len(t.seq) > 5:
            i = rng.randrange(2, len(t.seq) - 1)
            s = origin(day) + t.start + float(t.off[i])
            if a + cw.CHECK_BEFORE_S <= s <= b - 2700:
                out.append((s, tid, i))
    return out


def reporting(t) -> tuple[int, set]:
    """(when, the trips that have a bus) in one snapshot."""
    try:
        now, _, veh, _ = parse(*load_snapshot(t))
    except Exception:
        return t, set()
    return now, {v["trip"] for v in veh.values() if v["trip"]}


def chunk(args):
    day, stamps, model, picks, polls = args
    api = site(model)
    pred = model is not None
    seen, flagged, info, rec, traj, said = defaultdict(list), defaultdict(list), {}, {}, defaultdict(list), defaultdict(list)
    for t in stamps:
        try:
            raw = load_snapshot(t)
            api._fetch = lambda url, raw=raw: raw[0] if url == api.VP_URL else raw[1]
            api._feed, api.time = {"at": 0.0}, types.SimpleNamespace(time=lambda t=t: t, perf_counter=time.perf_counter, sleep=lambda s: None)
            # what the site remembers when nobody visits it: the trips its own poll every 15 minutes has seen
            api._seen = {day: {k: 0 for at, trips in polls if at < t for k in trips}}
            s = api._refresh()
        except Exception:
            continue
        now = s["now"]
        for x in s["trips"]:
            if x["start_date"] != day or x["sched"] is None:
                continue
            k = x["trip"]
            info[k] = (x["sched_start"], x["sched_end"], x["route"])
            if x["status"] in ("likely_ghost", "canceled", "late_start", "no_gps"):
                flagged[k].append((now, x["status"]))
            b = x["b"]
            if x["bus"] is not None:
                seen[k].append(x["bus"]["ts"])
            if b is not None:
                v = b.now - b.report_age
                if b.off_route < 150 and (not traj[k] or v > traj[k][-1][0]):
                    traj[k].append((v, b.s))
                for i in np.nonzero(np.isfinite(b.eta[:b.cur]) & (b.eta[:b.cur] <= now))[0]:
                    rec[(k, int(i))] = float(b.eta[i])
        if pred:
            for sch, tid, i in picks:
                left = sch - now
                if -30 < left <= cw.CHECK_BEFORE_S + 30 and (left + 30) % cw.CHECK_EVERY_S < 60:
                    x = s["by_trip"].get(tid)
                    eta = api.predicted(s, x).get(i) if x is not None and x["status"] == "tracked" else None
                    said[(sch, tid, i)].append((now, cw.judge(x, i, sch, eta, api.by_stop(x).get(i) if x is not None else None)))
    return dict(seen), dict(flagged), info, rec, dict(traj), dict(said)


def wilson(k, n, z=1.96):
    if not n:
        return None
    p, d = k / n, 1 + z * z / n
    m, h = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(100 * (m - h), 1), round(100 * (m + h), 1)]


share = lambda k, n: {"right": int(k), "of": int(n), "pct": round(100 * k / n, 1) if n else None, "ci": wilson(k, n)}


def segments(day) -> list[list[int]]:
    ts = [t for t in archive_snapshots() if time.strftime("%Y%m%d", time.localtime(t)) == day]
    cut = [0] + [i + 1 for i, (a, b) in enumerate(zip(ts, ts[1:])) if b - a > MAX_GAP_S] + [len(ts)]
    return [ts[a:b] for a, b in zip(cut, cut[1:]) if b - a > 1 and ts[b - 1] - ts[a] >= 3600]


def run_day(day, model, ex):
    from .schedpack import Pack
    P = Pack(DATA / "models" / "schedpack.npz")
    ghosts, alerts = [], []
    for seg in segments(day):
        ts = [t for i, t in enumerate(seg) if not i or t - seg[0] >= 0][:: 2 if np.median(np.diff(seg)) < 45 else 1]
        a, b = ts[0], ts[-1]
        picks = commutes(P, day, a, b) if model else []
        polls = list(ex.map(reporting, [min(seg, key=lambda t: abs(t - q)) for q in range(int(a), int(b), 900)]))
        jobs = [(day, z, model, [c for c in picks if z[0] - 60 <= c[0] <= z[-1] + cw.CHECK_BEFORE_S + 60], polls) for z in (ts[i:i + CHUNK] for i in range(0, len(ts), CHUNK))]
        seen, flagged, info, rec, traj, said = defaultdict(list), defaultdict(list), {}, {}, defaultdict(list), defaultdict(list)
        for S, F, I, R, T, D in ex.map(chunk, jobs):
            for dst, src in ((seen, S), (flagged, F), (traj, T), (said, D)):
                for k, v in src.items():
                    dst[k] += v
            info.update(I)
            rec.update(R)
        # ghosts
        for k, (st, end, route) in info.items():
            if st < a - 60 or end + 300 > b:  # must be watched from start to end
                continue
            g = [x for x, w in flagged.get(k, []) if w == "likely_ghost"]
            after = [x for x in seen.get(k, []) if g and x > g[0]]
            ghosts.append({"day": day, "trip": k, "route": route, "seen": bool(seen.get(k)), "flagged": g[0] if g else None, "shown": len(g),
                           "came_after_min": (min(after) - g[0]) / 60 if after else None, "after_start_min": (g[0] - st) / 60 if g else None,
                           "status": sorted({w for _, w in flagged.get(k, [])})})
        # alerts
        gps = {}
        for (sch, k, i), v in said.items():
            at = rec.get((k, i))
            if at is None and len(traj.get(k, [])) > 1:
                if k not in gps:
                    gps[k] = gps_arrivals(traj[k], P.trip(k).dist)
                at = None if math.isnan(gps[k][i]) else float(gps[k][i])
            first = next(((sch - t, w) for t, w in v if w in cw.ALERTS), None)
            alerts.append({"day": day, "late": None if at is None else at - sch, "seen": bool(seen.get(k)), "listed": k in info, "alert": first and first[1], "lead": first and first[0] / 60})
    return ghosts, alerts


def summarise(G, A) -> dict:
    f = [g for g in G if g["flagged"]]
    never = [g for g in f if not g["seen"]]
    came = sorted(g["came_after_min"] for g in f if g["came_after_min"] is not None)
    none = [g for g in G if not g["seen"]]
    out = {"ghosts": {"trips_followed": len(G), "flagged": len(f), "no_bus_ever_reported": share(len(never), len(f)),
                      "weighted_by_time_shown": round(100 * sum(g["shown"] for g in never) / max(1, sum(g["shown"] for g in f)), 1),
                      "no_bus_within_10_min": share(sum(g["came_after_min"] is None or g["came_after_min"] > 10 for g in f), len(f)),
                      "bus_appeared_later": {"trips": len(came), "median_min_after_flag": round(float(np.median(came)), 1) if came else None},
                      "trips_with_no_gps_at_all": len(none), "of_those_flagged": share(sum(bool(g["flagged"]) for g in none), len(none)),
                      "unflagged_why": dict(Counter("+".join(g["status"]) or "not listed long enough" for g in none if not g["flagged"])),
                      "by_day": {d: share(sum(not g["seen"] for g in f if g["day"] == d), sum(g["day"] == d for g in f)) for d in sorted({g["day"] for g in f})}}}
    # a commute has a known outcome when the bus's arrival was recorded, or no bus ever reported from the trip
    K = [a for a in A if a["listed"] and (a["late"] is not None or not a["seen"])]
    kinds = {}
    for w in cw.ALERTS:
        x = [a for a in K if a["alert"] == w]
        kinds[w] = {**share(sum(RIGHT[w](a["late"]) for a in x), len(x)), "median_lead_min": round(float(np.median([a["lead"] for a in x])), 1) if x else None}
    sent = [a for a in K if a["alert"]]
    out["alerts"] = {"commutes": len(A), "outcome_known": len(K), "sent": len(sent), "right": share(sum(RIGHT[a["alert"]](a["late"]) for a in sent), len(sent)), "by_kind": kinds,
                     "caught": {"5+ min late": share(sum(a["alert"] in ("late", "missing", "not_left") for a in K if a["late"] is not None and a["late"] >= 300), sum(a["late"] is not None and a["late"] >= 300 for a in K)),
                                "2+ min early": share(sum(a["alert"] == "early" for a in K if a["late"] is not None and a["late"] <= -120), sum(a["late"] is not None and a["late"] <= -120 for a in K)),
                                "no bus reported": share(sum(a["alert"] in ("missing", "canceled", "not_left") for a in K if a["late"] is None), sum(a["late"] is None for a in K))},
                     "quiet_when_fine": share(sum(not a["alert"] for a in K if a["late"] is not None and -60 < a["late"] < 180), sum(a["late"] is not None and -60 < a["late"] < 180 for a in K))}
    return out


def compare_rules(workers: int) -> dict:
    """Both ghost rules over the same recordings. The current one was chosen on Dec 1-2, so only later days are a fair test."""
    out = {}
    for rule in ("first", "current"):
        os.environ["GHOST_RULE"] = rule  # read by each worker in site()
        by = {}
        for day in DAYS:
            with ProcessPoolExecutor(workers) as ex:
                by[day] = run_day(day, None, ex)[0]
        for part, days in (("chosen_on", ["20261201", "20261202"]), ("held_out", [d for d in DAYS if d > "20261202"]), ("all", list(DAYS))):
            G = [g for d in days for g in by[d]]
            f = [g for g in G if g["flagged"]]
            none = [g for g in G if not g["seen"]]
            out.setdefault(part, {"days": days, "trips_followed": len(G), "trips_with_no_gps_at_all": len(none)})[rule] = {
                "flagged": len(f), "false_warnings": sum(g["seen"] for g in f), "precision": share(sum(not g["seen"] for g in f), len(f)),
                "caught": share(sum(bool(g["flagged"]) for g in none), len(none))}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--early", action="store_true")
    ap.add_argument("--rules", action="store_true")
    ap.add_argument("--day", action="append")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args(argv)
    if a.early:
        from .nowcast_train import pipeline, save
        days = ["20261201", "20261202"]
        b, widen, _ = pipeline(days, days[:1], days[-1])
        save(b, widen, EARLY, {"trained_on": days})
        return
    if a.rules:
        r = compare_rules(a.workers)
        RULES.write_text(json.dumps(r, indent=1) + "\n")
        print(json.dumps(r, indent=1))
        return
    G, A, t = [], [], time.time()
    for day in a.day or DAYS:
        with ProcessPoolExecutor(a.workers) as ex:  # one pool per day: each worker keeps that day's model
            g, x = run_day(day, DAYS[day], ex)
        G, A = G + g, A + x
        print(day, len(g), "trips", len(x), "commutes", f"{time.time() - t:.0f}s", flush=True)
    r = {"rules": {"late_s": cw.LATE_S, "early_s": cw.EARLY_S, "first_check_min": cw.CHECK_BEFORE_S / 60}, **summarise(G, A),
         "alerts_by_day": {d: summarise([], [x for x in A if x["day"] == d])["alerts"] for d in sorted({x["day"] for x in A})}}
    if not a.day:
        RESULTS.write_text(json.dumps(r, indent=1))
    print(json.dumps(r, indent=1))


if __name__ == "__main__":
    main()
