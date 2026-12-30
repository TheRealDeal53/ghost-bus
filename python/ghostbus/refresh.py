"""Repair the live arrival model from the monitor's own recordings, and only when that helps.

The monitor records 45 minutes of the feed every 3 hours. When drift.py says the model has slipped (and once a week in any
case), .github/workflows/retrain.yml runs this: it grows a few more trees on top of the live model, on what the live model
still gets wrong in the older recordings, and sits both models down to an exam on the newest ones, which neither has seen.
The new model is kept only if it is better beyond doubt (95% interval above zero, resampling whole trips) and its ranges
still hold. Nothing here deploys: the winner waits on a branch for deploy/deploy.sh and its tests.

  python -m ghostbus.refresh DIR [--since T] --out candidate.npz --report report.json    DIR: session_*.npz files
  python -m ghostbus.refresh --study    how fast faults are noticed and how much a refresh repairs -> data/eval/drift_metrics.json
"""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from . import DATA, drift
from .nowcast import FEATURES, habit_keys
from .nowcast_data import OUT, THIN
from .nowcast_train import MODEL, POINT, boot, conformal, full, load_model, pipeline, places, run_model
from .trees import flatten, predict

ROUNDS, EXAM, LEAST = 60, 3, 4  # trees to add; newest recordings kept for the exam; fewest recordings to learn from
ROWS = 500_000                  # learn from at most this many predictions
COVER = (74, 90)                # the ranges promise 80%
RESULTS = DATA / "eval" / "drift_metrics.json"
AT = {n: i for i, n in enumerate(FEATURES)}


def table(z, i) -> dict:
    """Rows i of a recording: the model's inputs, and how wrong the agency turned out to be, in minutes."""
    X, trip, k, t0, off = z["X"][i], z["trip"][i], z["k"][i].astype(int), z["t0"][i], z["official"][i]
    r, w, s, here = places(trip, k, X[:, AT["stops_ahead"]].astype(int))
    h = (off - t0) / 60
    return {"X": X, "trip": np.unique(trip, return_inverse=True)[1], "k": k, "t0": t0, "h": h, "y": (z["agency"][i] - off) / 60,
            **{f"key.{n}": v for n, v in habit_keys(r, w, s, here, h, t0).items()}}


def some(i, most, seed=0):
    return i if len(i) <= most else np.sort(np.random.default_rng(seed).choice(i, most, replace=False))


def read(f, most=10**9) -> dict:
    """One recording, or a random part of it: a month of them would not fit in memory."""
    with np.load(f) as z:
        z = {k: z[k] for k in ("X", "trip", "k", "t0", "official", "agency")}
    return table(z, some(np.nonzero(np.isfinite(z["agency"]) & (z["agency"] >= z["t0"]))[0], int(most)))


def join(parts: list[dict]) -> dict:
    """Several recordings as one. A trip in two of them counts as two: hours apart, it is another bus or another day."""
    n = np.cumsum([0] + [int(p["trip"].max()) + 1 for p in parts])
    return {k: np.concatenate([p[k] + n[i] if k == "trip" else p[k] for i, p in enumerate(parts)]) for k in parts[0]}


def trees(m, X, chunk=20000):
    return np.concatenate([predict(m, X[i:i + chunk]) for i in range(0, len(X), chunk)])


def grow(m: dict, d: dict, rounds=ROUNDS) -> dict:
    """The model with more trees, fitted to what it still gets wrong in d. The range moves along with the prediction and is
    then set again so that 80% of d lands inside."""
    import xgboost as xgb
    i = some(np.arange(len(d["y"])), ROWS)
    d = {k: v[i] for k, v in d.items()}
    X = full(d, m["habits"])
    was = trees(m["point"], X)
    b = xgb.train({**POINT, "max_depth": 5, "min_child_weight": 200, "tree_method": "hist", "nthread": 8, "seed": 0}, xgb.QuantileDMatrix(X, d["y"], base_margin=was), rounds)
    new, out = flatten(b), dict(m)
    for part in ("point", "q10", "q90"):
        o, n = m[part], len(m[part]["left"])
        shift = lambda a: np.where(a < 0, -1, a + n).astype(np.int32)
        out[part] = {"left": np.r_[o["left"], shift(new["left"])], "right": np.r_[o["right"], shift(new["right"])], "root": np.r_[o["root"], new["root"] + n].astype(np.int32),
                     **{k: np.r_[o[k], new[k]] for k in ("feat", "cond", "dleft")}, "base": o["base"]}
    gap = float(np.abs(trees(out["point"], X[:3000]) - b.inplace_predict(X[:3000], base_margin=was[:3000])).max())
    assert gap < 1e-3, f"numpy trees disagree with XGBoost by {gap}"
    out["widen"] = np.array(conformal(trees(out["q10"], X), trees(out["q90"], X), d["y"], d["h"]))
    return out


def exam(old: dict, new: dict, d: dict) -> dict:
    """Both models on the same buses. better_ci is the 95% interval of how much smaller the new model's error is."""
    y, (a, la, ha), (b, lb, hb) = d["y"], run_model(old, d), run_model(new, d)
    r = boot(d["trip"], np.abs(y - a), np.abs(y - b), 1000)
    inside = lambda lo, hi: round(100 * float(np.mean((y >= lo) & (y <= hi))), 1)
    out = {"predictions": len(y), "trips": r["trips"], "official_mae_min": round(float(np.abs(y).mean()), 3), "live_mae_min": r["official_mae_min"], "new_mae_min": r["ours_mae_min"],
           "better_pct": r["improvement_pct"], "better_ci": r["improvement_ci"], "live_in_range_pct": inside(la, ha), "new_in_range_pct": inside(lb, hb)}
    return {**out, "keep_new": bool(out["better_ci"][0] > 0 and COVER[0] <= out["new_in_range_pct"] <= COVER[1])}


def save(m: dict, path, info: dict):
    z = {f"{a}.{k}": v for a in ("point", "q10", "q90") for k, v in m[a].items()}
    was = np.load(MODEL)
    np.savez_compressed(path, widen=m["widen"], features=was["features"], info=np.array(json.dumps(info)), **z, **m["habits"].arrays())


# ---------------------------------------------------------------- the study: past days, cut into what the monitor would have recorded
FAULTS = {"nothing wrong": "none", "GPS inputs lost": "gps", "stop times lost": "stops", "learned averages no longer match": "habits", "the agency shifts all its times by a minute": "shift"}


def fault(d: dict, kind: str) -> dict:
    d = {**d, "X": d["X"].copy()}
    X = d["X"]
    if kind == "stops":
        X[:, [AT[c] for c in ("obs_delay", "obs_trend", "obs_age", "obs_minus_official")]] = np.nan
    if kind == "gps":
        X[:, [AT[c] for c in ("gps_delay", "gps_minus_official", "off_route_m")]] = np.nan
    if kind == "habits":
        d |= {k: np.full_like(v, -1) for k, v in d.items() if k.startswith("key.")}
    if kind == "shift":
        X[:, [AT[c] for c in ("h_official", "official_delay", "delay_gain")]] += 1
        X[:, [AT[c] for c in ("obs_minus_official", "gps_minus_official")]] -= 1
        d["y"], d["h"] = d["y"] - 1, d["h"] + 1
    return d


def checks(day: str, every_s: int) -> dict:
    """{start: the predictions a live check starting then would score}: per bus and minute, for 9 minutes, the stop closest to 10 minutes away."""
    z = np.load(OUT / f"{day}.npz")
    z = {k: z[k] for k in ("X", "trip", "k", "t0", "official", "agency")}
    h = (z["official"] - z["t0"]) / 60
    i = np.nonzero((np.abs(h - 10) <= 1.5) & (z["agency"] >= z["t0"]))[0]
    trip = np.unique(z["trip"][i], return_inverse=True)[1].astype(np.int64)
    o = np.lexsort((np.abs(h[i] - 10), trip, z["t0"][i]))
    i, trip = i[o], trip[o]
    one = np.r_[True, (np.diff(z["t0"][i]) != 0) | (np.diff(trip) != 0)]
    i, trip = i[one], trip[one]
    t, k, out = z["t0"][i], z["k"][i].astype(np.int64), {}
    for a in range(int(z["t0"].min()), int(z["t0"].max()) - 2700, every_s):
        q = np.nonzero((t >= a) & (t < a + 540))[0]
        q = q[np.sort(np.unique(trip[q] * 1000 + k[q], return_index=True)[1])]
        if len(np.unique(trip[q])) >= drift.MIN_TRIPS:
            out[a] = table(z, i[q])
    return out


def recordings(day: str) -> list[dict]:
    """The day as the monitor's 45-minute recordings (nowcast_data.session): rows of the first 25 minutes whose arrival is known by the end."""
    z = np.load(OUT / f"{day}.npz")
    z = {k: z[k] for k in ("X", "trip", "k", "t0", "official", "agency")}
    n, rel = np.divmod(z["t0"] - z["t0"].min(), 10800)
    ok = (rel < 1500) & (z["agency"] >= z["t0"]) & (z["official"] <= z["t0"] - rel + 1800) & np.isin(z["t0"], np.unique(z["t0"])[::THIN])
    return [table(z, np.nonzero(ok & (n == j))[0]) for j in range(int(n.max()) + 1) if (ok & (n == j)).sum() > 1000]


def signals(learn: list[str], judge: list[str]) -> dict:
    """{fault: {day: the signal of each check, half an hour apart}}, from a model that never saw the days it is judged on."""
    b, widen, hab, _ = pipeline(learn, rows=1_300_000)
    point, L = flatten(b["point"]), {k: {} for k in FAULTS}
    for day in judge:
        for d in checks(day, 1800).values():
            for name, kind in FAULTS.items():
                e = fault(d, kind)
                L[name].setdefault(day, []).append(float(np.log(np.abs(e["y"] - trees(point, full(e, hab))).mean() / np.abs(e["y"]).mean())))
    return L


def repair(name: str) -> dict:
    """The model of Dec 1-27 is live, the fault starts on Dec 28, the exam is Dec 29."""
    live, rec = load_model(OUT / "holdout_model.npz"), recordings("20261228")
    e = fault(join(list(checks("20261229", 1800).values())), FAULTS[name])
    return {f"{n}_recordings": exam(live, grow(live, fault(join(rec[-n:]), FAULTS[name])), e) for n in (LEAST, len(rec))}


def study() -> dict:
    rng = np.random.default_rng(1)
    halves = (["20261201", "20261214", "20261227", "20261229"], ["20261202", "20261226", "20261228"])
    broken = ("nothing wrong", "GPS inputs lost", "learned averages no longer match", "the agency shifts all its times by a minute")
    with ProcessPoolExecutor(3) as ex:
        one, two, fixed = ex.submit(signals, *halves), ex.submit(signals, *halves[::-1]), list(ex.map(repair, broken))
        L = {k: one.result()[k] | two.result()[k] for k in FAULTS}
    normal = np.concatenate(list(L["nothing wrong"].values()))
    days = sorted(L["nothing wrong"])

    def history(name, n):  # whole days drawn at random, so a day's own level stays in; checks 3 hours apart
        out = []
        while len(out) < n:
            v = L[name][days[rng.integers(len(days))]]
            out += v[rng.integers(6)::6]
        return [{"t": i, "model": "m", "scored": 2000, "trips": 400, "official_mae_min": 1.0, "ours_mae_min": float(np.exp(x)), "range_coverage_pct": 80} for i, x in enumerate(out[:n])]

    def alarm(rows):
        return next((i for i in range(1, len(rows) + 1) if drift.state(rows[:i])["drift"]), None)

    per_day, N = 6, 300
    res = {"checks": len(normal), "days": days, "signal": {"mean": round(float(normal.mean()), 3), "sd": round(float(normal.std()), 3)}, "alarm": {k: getattr(drift, k) for k in ("EXPECTED", "SPREAD", "SLACK", "ALARM")},
           "false_alarms": {"histories": N, "days_each": 40, "with_an_alarm": sum(alarm(history("nothing wrong", 40 * per_day)) is not None for _ in range(N))}, "faults": {}}
    for name in list(FAULTS)[1:]:
        gain = 100 * (1 - np.exp(np.mean(np.concatenate(list(L[name].values())))))
        d = [alarm(history(name, 60)) for _ in range(N)]
        hit = [x for x in d if x]
        res["faults"][name] = {"better_than_agency_pct": round(float(gain), 1), "noticed_pct": round(100 * len(hit) / N), **({"checks_to_notice": {"median": int(np.median(hit)), "p90": int(np.percentile(hit, 90))}, "hours_to_notice": int(np.median(hit)) * 3} if len(hit) > N / 2 else {})}
    return {**res, "repair": {"live_model_from": "20261201 to 20261227", "recordings_from": "20261228", "exam": "20261229", "faults": dict(zip(broken, fixed))}}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sessions", nargs="?", type=Path)
    ap.add_argument("--since", type=int, default=0, help="only recordings that start after this moment (when the trouble began)")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--report", type=Path)
    ap.add_argument("--study", action="store_true")
    a = ap.parse_args(argv)
    if a.study:
        RESULTS.write_text(json.dumps(study(), indent=1))
        return
    files = sorted((f for f in a.sessions.rglob("session_*.npz") if int(f.stem.split("_")[1]) >= a.since), key=lambda f: int(f.stem.split("_")[1]))
    live = load_model()
    r = {"at": int(time.time()), "live_model": live["info"]["exported"], "recordings": len(files), "since": a.since or None}
    if len(files) < LEAST + EXAM:
        r |= {"keep_new": False, "why": f"{len(files)} recordings, {LEAST + EXAM} needed"}
    else:
        learn, test = join([read(f, 2 * ROWS / (len(files) - EXAM)) for f in files[:-EXAM]]), join([read(f) for f in files[-EXAM:]])
        new = grow(live, learn)
        r |= {"learned_from": len(files) - EXAM, "exam_on": EXAM, **exam(live, new, test)}
        r["why"] = "better beyond doubt on recordings neither model had seen" if r["keep_new"] else "not better beyond doubt, so the live model stays"
        if r["keep_new"] and a.out:
            when = time.strftime("%Y-%m-%d")
            save(new, a.out, {**live["info"], "exported": when, "refreshed": when, "refreshed_with": len(files) - EXAM, "trees": live["info"]["trees"] + 3 * ROUNDS})
    if a.report:
        a.report.write_text(json.dumps(r, indent=1))
    print(json.dumps(r, indent=1))


if __name__ == "__main__":
    main()
