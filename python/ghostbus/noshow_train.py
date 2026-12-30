"""Train and judge the missing-bus model (noshow.py).

Every recorded minute is replayed through noshow.rows with the memory the live site has when nobody visits it: one look at
the bus positions every 5 minutes. A trip counts when it was recorded from before its start until 45 minutes after it (and
5 minutes past its end). What it learns to foresee:
  no show    no bus ever reported from the trip, and the agency never assigned one
Trips whose assigned bus stayed silent are left out of the truth (`silent`): that is a broken GPS unit as easily as a missing
bus. So are lines that often run without GPS, and trips the agency itself canceled.

The model averages a table (how often no bus came, by the run's situation and the minutes since the start) with boosted trees
on the same columns. Each is also scored alone.

  python -m ghostbus.noshow_train                      judge every day by a table that has not seen it, choose the bar, then learn
                                                       from all days -> data/models/noshow.npz, data/eval/noshow_metrics.json  (~1 min)
  python -m ghostbus.noshow_train --score 20261230     the exported model on a day recorded after it was frozen (a clean test)

Dec 28 and 29 began as test days. The design changed after they had been looked at, so they were moved to the days used to
choose, and only days recorded after the export count as a test. What they showed at the time is kept under "first_check".
"""
from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from . import DATA
from . import noshow as ns
from .looks import Memory, on_trips
from .noshow import FEATURES, SITUATIONS, STEPS, TRACKED, Runs, rows
from .nowcast import origin, parse
from .realtime import archive_snapshots, load_snapshot
from .trees import flatten, predict

DAYS = ["20261201", "20261202", "20261214", "20261226", "20261227", "20261228", "20261229"]
MODEL, RESULTS = DATA / "models" / "noshow.npz", DATA / "eval" / "noshow_metrics.json"
LOOK_S, MAX_GAP_S = 290, 200
WANTED = 0.85  # of the warnings, at least this share must be right on the days used to choose
PAR = dict(objective="binary:logistic", max_depth=3, eta=.06, subsample=.8, colsample_bytree=.8, min_child_weight=1, reg_lambda=3, tree_method="hist", nthread=4, seed=0,
           monotone_constraints=tuple({"run_no_show": 1, "since_start": 1, "line_now": -1}.get(n, 0) for n in FEATURES))
ROUNDS = 100
F = {n: i for i, n in enumerate(FEATURES)}
_pack = None


def pack():
    global _pack
    if _pack is None:
        from .schedpack import Pack
        _pack = Pack(DATA / "models" / "schedpack.npz")
    return _pack


def replay(day: str) -> dict:
    """{keys, X, T, trips}: one row per trip without a bus and minute; trips: {(trip, day): what became of it}."""
    P, runs = pack(), Runs(pack())
    ts = [t for t in archive_snapshots() if time.strftime("%Y%m%d", time.localtime(t)) == day]
    cut = [0] + [i + 1 for i, (a, b) in enumerate(zip(ts, ts[1:])) if b - a > MAX_GAP_S] + [len(ts)]
    keys, X, T, trips, memory = [], [], [], {}, Memory()
    for a, b in zip(cut, cut[1:]):
        if ts[b - 1] - ts[a] < 3600:
            continue
        looked, prev, first, assigned, canceled = 0, 0, {}, set(), set()
        for t in ts[a:b]:
            if t - prev < 55:
                continue
            try:
                _, now, veh, ups = parse(*load_snapshot(t))
            except Exception:
                continue
            prev = t
            for v in veh.values():
                if v["trip"]:
                    first.setdefault((v["trip"], v["start_date"]), now)
            assigned |= {(u["trip"], u["start_date"]) for u in ups if u["vehicle"]}
            canceled |= {(u["trip"], u["start_date"]) for u in ups if u["canceled"]}
            if now - looked >= LOOK_S:
                looked = now
                memory.add(now, on_trips(veh.values()), len(veh))
            k, x = rows(P, runs, origin, now, veh, ups, memory, {})
            keys += k
            X.append(x)
            T += [now] * len(k)
        for k in set(keys):
            t = P.trip(k[0])
            st = origin(k[1]) + t.start
            if ts[a] <= st - 60 and max(st + t.off[-1] + 300, st + 2700) <= ts[b - 1]:
                trips[k] = {"route": t.route, "line": t.route_name, "start": st, "came": first.get(k), "assigned": k in assigned, "canceled": k in canceled, "run": int(P.trip_block[P.ix[k[0]]])}
    X, T = np.concatenate(X), np.array(T)
    ok = np.array([k in trips and not trips[k]["canceled"] and not (trips[k]["came"] and trips[k]["came"] <= t) for k, t in zip(keys, T)])
    # every trip of the day counts for how often a line reports, canceled ones aside
    return {"keys": [k for k, z in zip(keys, ok) if z], "X": X[ok], "T": T[ok], "trips": trips}


def rates(days: list[dict]) -> dict:
    """{route id: share of its trips that had a bus}. Streetcars run on their own system and are never judged."""
    n = defaultdict(lambda: [2.0, 2.05])  # a line we know little about is taken to report
    for d in days:
        for v in d["trips"].values():
            if not v["canceled"]:
                n[v["route"]][0] += v["came"] is not None
                n[v["route"]][1] += 1
    tram = {r for r, name in zip(pack().meta["routes"], pack().meta["route_names"]) if "streetcar" in name.lower()}
    return {**{r: a / b for r, (a, b) in n.items()}, **{r: 0.0 for r in tram}}


def table(d: dict, rt: dict):
    """(columns, no show?, weight, rows kept) on lines that report. Each trip weighs the same, however long it was listed."""
    X, tr = d["X"].copy(), d["trips"]
    X[:, F["line_rate"]] = [rt.get(tr[k]["route"], 1.0) for k in d["keys"]]
    silent = np.array([tr[k]["came"] is None and tr[k]["assigned"] for k in d["keys"]])
    m = np.nonzero((X[:, F["line_rate"]] >= TRACKED) & ~silent)[0]
    _, g, n = np.unique([d["keys"][i][0] for i in m], return_inverse=True, return_counts=True)
    return X[m], np.array([tr[d["keys"][i]]["came"] is None for i in m], np.float32), 1 / n[g], m


def learn(days: list[dict]) -> np.ndarray:
    """Share of trips that never had a bus, by situation and step. A trip counts once in a cell. Two made-up trips at the
    situation's overall rate steady the small cells, and the chance never falls as time passes without a bus."""
    n, k = np.zeros((len(SITUATIONS), len(STEPS))), np.zeros((len(SITUATIONS), len(STEPS)))
    for d in days:
        X, y, _, m = table(d, rates([o for o in days if o is not d] or days))
        s, q = ns.situation(X), ns.step(X)
        cells = {(d["keys"][i], a, b, z) for i, a, b, z in zip(m, s, q, y) if a >= 0}
        for _, a, b, z in cells:
            n[a, b] += 1
            k[a, b] += z
    base = (k.sum(1) + .5) / (n.sum(1) + 1)
    return np.maximum.accumulate((k + 2 * base[:, None]) / (n + 2), axis=1)


def boosted(days: list[dict]):
    import xgboost as xgb
    Z = [table(d, rates([o for o in days if o is not d] or days)) for d in days]
    X, y, w = (np.concatenate([z[i] for z in Z]) for i in range(3))
    return xgb.train(PAR, xgb.DMatrix(X, y, weight=w), ROUNDS)


def in_log_odds(b) -> dict:
    """The trees as arrays. XGBoost stores a classifier's base score as a probability; the site adds log-odds."""
    t = flatten(b)
    t["base"] = np.float64(np.log(t["base"] / (1 - t["base"])))
    return t


def overdue_rule(X) -> np.ndarray:
    """What the site did until Dec 29: 15 minutes overdue, not nearly over, not expected late, no later trip under way."""
    f = lambda n: X[:, F[n]]
    return ((f("since_start") >= 15) & (f("to_end") > 5) & (f("agency_delay") < 10) & (f("run_ahead") == 0)).astype(float)


def outcomes(d: dict, rt: dict, p: np.ndarray, m: np.ndarray, bar: float) -> list[dict]:
    """One entry per trip on a line that reports: when it was first called a likely ghost, and whether a bus came."""
    first = {}
    for q, i in zip(p, m):
        if q >= bar:
            first.setdefault(d["keys"][i], d["T"][i])
    out = []
    for k, v in d["trips"].items():
        if v["canceled"] or rt.get(v["route"], 1.0) < TRACKED or (v["came"] is None and v["assigned"]):
            continue
        out.append({"line": v["line"], "run": (k[1], v["run"]), "no_show": v["came"] is None, "flag_min": (first[k] - v["start"]) / 60 if k in first else None,
                    "came_after_flag_min": (v["came"] - first[k]) / 60 if k in first and v["came"] else None})
    return out


def share(k, n, z=1.96) -> dict:
    if not n:
        return {"right": 0, "of": 0, "pct": None, "ci": None}
    p, d = k / n, 1 + z * z / n
    c, h = (p + z * z / (2 * n)) / d, z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return {"right": int(k), "of": int(n), "pct": round(100 * k / n, 1), "ci": [round(100 * float(c - h), 1), round(100 * float(c + h), 1)]}


def summary(o: list[dict], boot=1000) -> dict:
    f, g = [x for x in o if x["flag_min"] is not None], [x for x in o if x["no_show"]]
    r = {"trips": len(o), "no_shows": len(g), "warnings": len(f), "right": share(sum(x["no_show"] for x in f), len(f)),
         "caught": share(sum(x["flag_min"] is not None for x in g), len(g)), "caught_before_due": share(sum(x["flag_min"] is not None and x["flag_min"] <= 0 for x in g), len(g)),
         "caught_within_5_min": share(sum(x["flag_min"] is not None and x["flag_min"] <= 5 for x in g), len(g)),
         "wrong_then_came_after_min": sorted(round(x["came_after_flag_min"]) for x in f if not x["no_show"])}
    # trips of one run stand or fall together, so the intervals resample whole runs
    by = defaultdict(list)
    for x in f + [x for x in g if x["flag_min"] is None]:
        by[x["run"]].append(x)
    if by and boot:
        rng, B = np.random.default_rng(1), [(sum(x["no_show"] and x["flag_min"] is not None for x in v), sum(x["flag_min"] is not None for x in v), sum(x["no_show"] for x in v)) for v in by.values()]
        B = np.array(B)[rng.integers(0, len(B), (boot, len(B)))].sum(1)
        for name, a in (("right", 1), ("caught", 2)):
            r[name]["ci_by_run"] = [round(100 * float(x), 1) for x in np.nanpercentile(B[:, 0] / np.where(B[:, a], B[:, a], np.nan), [2.5, 97.5])]
        r["runs_with_a_missing_bus"] = len({x["run"] for x in g})
    return r


def calibration(D: dict, parts: dict) -> list[dict]:
    """Does "a 70% chance" mean 70%? parts: {day: (columns, truth, rows, chances)}; each trip counts once per step."""
    met, p, y = set(), [], []
    for d, (X, truth, m, q) in parts.items():
        for i, c, z, a in zip(m, q, truth, ns.step(X)):
            if (D[d]["keys"][i], a) not in met:
                met.add((D[d]["keys"][i], a))
                p.append(c)
                y.append(z)
    p, y = np.array(p), np.array(y)
    return [{"said_pct": round(100 * float(p[q].mean())), "happened_pct": round(100 * float(y[q].mean())), "looks": int(q.sum())}
            for lo, hi in ((0, .05), (.05, .2), (.2, .5), (.5, .8), (.8, 1.01)) if (q := (p >= lo) & (p < hi)).any()]


def why(days: list[dict], rt: dict) -> dict:
    n = lambda f: sum(f(v, rt.get(v["route"], 1.0) >= TRACKED) for d in days for v in d["trips"].values() if v["came"] is None and not v["canceled"])
    return {"trips_without_gps": n(lambda v, ok: 1), "on_lines_that_often_run_without_gps": n(lambda v, ok: not ok), "with_a_bus_assigned_that_stayed_silent": n(lambda v, ok: ok and v["assigned"]),
            "no_sign_of_a_bus": n(lambda v, ok: ok and not v["assigned"]), "lines_not_judged": sorted({v["line"] for d in days for v in d["trips"].values() if rt.get(v["route"], 1.0) < TRACKED})}


def export(data: list[dict], days: list[str], bar: float, path) -> tuple:
    """Learn from these days and write the model file. Returns (info, table, line rates, largest gap to XGBoost's own answer)."""
    import xgboost as xgb
    tab, booster, rt = learn(data), boosted(data), rates(data)
    tr, r = in_log_odds(booster), sorted(rt)
    info = {"trained_on": days, "exported": time.strftime("%Y-%m-%d %H:%M"), "trips": sum(len(d["trips"]) for d in data)}
    np.savez_compressed(path, features=np.array(FEATURES), steps=np.array(STEPS), table=tab, bar=bar, routes=np.array(r), rates=np.array([round(rt[x], 4) for x in r]),
                        info=np.array(json.dumps(info)), **{f"t.{k}": v for k, v in tr.items()})
    X = table(data[-1], rt)[0]
    gap = float(np.abs(1 / (1 + np.exp(-predict(tr, X))) - booster.predict(xgb.DMatrix(X))).max())
    assert gap < 1e-4, f"numpy trees disagree with XGBoost by {gap}"
    return info, tab, rt, gap


def score(day: str) -> None:
    """The exported model, frozen, on a day it has never seen."""
    m, d = ns.Model(MODEL, predict), replay(day)
    if day in m.info["trained_on"]:
        raise SystemExit(f"{day} was used to build this model: not a test")
    X, truth, _, rows_ = table(d, m.rates)
    q = m.chances(X)
    r = {"model": m.info, "overdue_rule": summary(outcomes(d, m.rates, overdue_rule(X), rows_, .5)), "model_result": summary(outcomes(d, m.rates, q, rows_, m.bar)),
         "said_and_happened": calibration({day: d}, {day: (X, truth, rows_, q)})}
    res = json.loads(RESULTS.read_text())
    res.setdefault("prospective", {})[day] = r
    RESULTS.write_text(json.dumps(res, indent=1) + "\n")
    print(json.dumps(r, indent=1))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", default=",".join(DAYS))
    ap.add_argument("--score", metavar="YYYYMMDD")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args(argv)
    if a.score:
        return score(a.score)
    t0, days = time.time(), a.days.split(",")
    with ProcessPoolExecutor(a.workers) as ex:
        D = dict(zip(days, ex.map(replay, days)))
    print("replayed", {d: len(v["trips"]) for d, v in D.items()}, f"{time.time() - t0:.0f}s", flush=True)
    held = {}  # every day is judged by a model that has not seen it
    for d in days:
        rest = [D[x] for x in days if x != d]
        rt = rates(rest)
        X, truth, _, m = table(D[d], rt)
        tab, tr = learn(rest), in_log_odds(boosted(rest))
        both, s = ns.chances(tab, tr, predict, X), ns.situation(X)
        alone = np.where(s < 0, 0.0, tab[s, ns.step(X)])
        held[d] = rt, m, {"average": both, "table": alone, "boosted trees": 2 * both - alone, "overdue rule": overdue_rule(X)}, X, truth
    pooled = lambda name, bar, boot=0: summary([o for d in days for o in outcomes(D[d], held[d][0], held[d][2][name], held[d][1], bar)], boot)
    tried = {"average": {}, "table": {}, "boosted trees": {}}
    for name in tried:
        for bar in np.arange(.4, .96, .05).round(2):
            s = pooled(name, bar)
            tried[name][float(bar)] = {"right_pct": s["right"]["pct"], "caught_pct": s["caught"]["pct"], "before_due_pct": s["caught_before_due"]["pct"], "within_5_min_pct": s["caught_within_5_min"]["pct"], "warnings": s["warnings"]}
            print(f"{name:14s}", bar, *tried[name][float(bar)].values())
    bar = min((b for b, r in tried["average"].items() if (r["right_pct"] or 0) >= 100 * WANTED), default=max(tried["average"]))
    everything = list(D.values())
    info, tab, allr, gap = export(everything, days, bar, MODEL)
    old = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    res = {"model": info, "situations": SITUATIONS, "steps_min": STEPS, "table_pct": {s: [round(100 * float(x)) for x in row] for s, row in zip(SITUATIONS, tab)}, "bar": bar, "bars_tried": tried,
           "held_out_days": {"overdue_rule": pooled("overdue rule", .5, 1000), "model": pooled("average", bar, 1000),
                             "said_and_happened": calibration(D, {d: (h[3], h[4], h[1], h[2]["average"]) for d, h in held.items()})}, "numpy_vs_xgboost_max_gap": gap,
           "why_no_gps_is_not_proof": why(everything, allr), **{k: old[k] for k in ("first_check", "prospective") if k in old}}
    RESULTS.write_text(json.dumps(res, indent=1) + "\n")
    print(json.dumps({k: v for k, v in res.items() if k not in ("bars_tried", "first_check")}, indent=1), f"{time.time() - t0:.0f}s, {MODEL.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
