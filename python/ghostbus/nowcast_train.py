"""Train, validate and export the single-snapshot arrival model.

Protocol (choices were made on earlier days only, never on the test day):
  point       XGBoost on the error of the official ETA, absolute-error loss
  habits      what past days showed about each line, stop and stretch of road (nowcast.Habits). A training row never
              sees its own day in them, so the model learns how far to trust them on a day that has not happened yet
  range       10th/90th-percentile models trained on all but the last training day, then widened or narrowed per
              horizon band on that day so that ~80% of arrivals land inside (conformalized
              quantile regression); the test day plays no part in this
  test        the latest day, never used for training, tuning or calibration
  uncertainty 95% intervals from resampling whole trips: predictions within one trip are
              strongly correlated, so resampling rows would make them far too narrow
Scored against both ground truths of nowcast_data.py, and against the baselines that would
expose an illusory gain (constant or per-horizon offset; carrying the current delay forward).

  python -m ghostbus.nowcast_train                 validate + export the production model
  python -m ghostbus.nowcast_train --score DAY     score the exported (frozen) model on DAY
"""
from __future__ import annotations

import argparse
import json
import time

import numpy as np

from . import DATA
from .nowcast import FEATURES, HABITS, Habits, habit_keys, number
from .nowcast_data import OUT
from .schedpack import Pack
from .trees import flatten, predict

BANDS = np.array([0, 2, 5, 10, 15, 20, 30.01])  # minutes ahead (official ETA)
MODEL = DATA / "models" / "nowcast.npz"
RESULTS = DATA / "eval" / "nowcast_metrics.json"
COLUMNS = FEATURES + HABITS
SHRINK = {"err_line": 400, "err_line_hour": 400, "err_stop": 400, "err_stop_ahead": 400, "err_between": 200, "late_there": 280}  # rows of plain average mixed in
POINT = dict(objective="reg:absoluteerror", max_depth=8, eta=.05, subsample=.8, colsample_bytree=.6, min_child_weight=100)
QUANT = dict(objective="reg:quantileerror", max_depth=6, eta=.08, subsample=.8, colsample_bytree=.7, min_child_weight=100)


_pack = None


def places(trip, k, ahead) -> tuple:
    """(line, direction, stop, the stop the bus was at) of each row, as the agency's own numbers."""
    global _pack
    _pack = _pack or Pack(DATA / "models" / "schedpack.npz")
    u, inv = np.unique(trip, return_inverse=True)
    T, ids = [_pack.trip(x) for x in u], np.array([number(s) for s in _pack.meta["stops"]])
    first, flat = np.cumsum([0] + [len(t.stop) for t in T]), np.concatenate([ids[t.stop] for t in T])
    return np.array([number(t.route) for t in T])[inv], np.array([t.dir for t in T])[inv], flat[first[inv] + k], flat[first[inv] + np.maximum(0, k - ahead)]


def load(day: str, frac: float = 1.0, seed: int = 0, truth: str = "agency") -> dict:
    """One day's predictions with a known outcome (a random `frac` of them), and the day's totals for the habits (from all)."""
    z = np.load(OUT / f"{day}.npz")
    t0, X, off, sch, at = z["t0"], z["X"], z["official"], z["sched"], z[truth]
    i = np.nonzero(np.isfinite(at) & (at >= t0))[0]
    r, w, s, here = places(z["trip"][i], z["k"][i].astype(int), X[i, FEATURES.index("stops_ahead")].astype(int))
    keys = habit_keys(r, w, s, here, (off[i] - t0[i]) / 60, t0[i])
    val = {"err": np.clip((at[i] - off[i]) / 60, -8, 8), "late": np.clip((at[i] - sch[i]) / 60, -10, 30)}
    sums = {}
    for n in SHRINK:
        u, inv = np.unique(keys[n], return_inverse=True)
        sums[n] = u, np.bincount(inv, val[n.split("_")[0]]), np.bincount(inv).astype(float)
    if frac < 1:
        j = np.sort(np.random.default_rng(seed).choice(len(i), int(len(i) * frac), replace=False))
        i, keys = i[j], {n: v[j] for n, v in keys.items()}
    d = {k: z[k][i] for k in ("agency", "gps", "trip", "route")} | {"t0": t0[i], "official": off[i], "sched": sch[i], "X": X[i]}
    d |= {f"key.{n}": v for n, v in keys.items()} | {"sums": sums}
    d["y"] = ((d["agency"] - d["official"]) / 60).astype(np.float32)
    d["ygps"] = ((d["gps"] - d["official"]) / 60).astype(np.float32)
    d["h"] = (d["official"] - d["t0"]) / 60
    return d


def resolvable(d: dict, margin_s: int = 900) -> dict:
    """Drop predictions whose stop was due less than 15 min before the archive ends. A bus still on its
    way then has no recorded arrival, so keeping them would favour buses that came early."""
    keep = d["official"] <= d["t0"].max() - margin_s
    return {k: v if k == "sums" else v[keep] for k, v in d.items()}


def habits(days: list[dict]) -> Habits:
    """The averages over these days, from each day's totals."""
    out = {}
    for n, m in SHRINK.items():
        u, inv = np.unique(np.concatenate([d["sums"][n][0] for d in days]), return_inverse=True)
        s, c = (np.bincount(inv, np.concatenate([d["sums"][n][i] for d in days])) for i in (1, 2))
        mean = s.sum() / c.sum()
        out[n] = u, (s + m * mean) / (c + m), mean
    return Habits(out)


def full(d: dict, h: Habits) -> np.ndarray:
    """All the model's columns: the live features and the habits."""
    return np.hstack([d["X"], h.columns({k[4:]: v for k, v in d.items() if k.startswith("key.")})])


def fit(X, y, params, rounds, seed=0):
    import xgboost as xgb
    return xgb.train({**params, "tree_method": "hist", "nthread": 8, "seed": seed}, xgb.QuantileDMatrix(X, y), rounds)


def conformal(lo, hi, y, h, cover=0.8) -> list[float]:
    out = []
    for a, b in zip(BANDS, BANDS[1:]):
        m = (h >= a) & (h < b)
        e = np.maximum(lo[m] - y[m], y[m] - hi[m])
        out.append(float(np.quantile(e, min(1.0, cover * (1 + 1 / max(1, m.sum()))))) if m.any() else 0.0)
    return out


def band(h):
    return np.clip(np.searchsorted(BANDS, h, "right") - 1, 0, len(BANDS) - 2)


def boot(trip, base, ours, n=2000, seed=1) -> dict:
    """Paired trip-level bootstrap of MAE and of the relative improvement."""
    _, g = np.unique(trip, return_inverse=True)
    c, b, o = np.bincount(g), np.bincount(g, base), np.bincount(g, ours)
    rng = np.random.default_rng(seed)
    w = rng.multinomial(len(c), np.full(len(c), 1 / len(c)), n)
    N, B, O = w @ c, w @ b, w @ o
    ci = lambda v, k: [round(float(x), k) for x in np.percentile(v, [2.5, 97.5])]
    return {"rows": int(len(trip)), "trips": int(len(c)), "official_mae_min": round(float(base.mean()), 3),
            "ours_mae_min": round(float(ours.mean()), 3), "official_ci": ci(B / N, 3), "ours_ci": ci(O / N, 3),
            "improvement_pct": round(100 * (1 - float(ours.sum() / base.sum())), 1), "improvement_ci": ci(100 * (1 - O / B), 1)}


def evaluate(d: dict, corr: np.ndarray, lo=None, hi=None, train_ref=None) -> dict:
    y, h = d["y"], d["h"]
    e0, e1 = np.abs(y), np.abs(y - corr)
    sel = {"10min": (h >= 9) & (h < 11), "all": h > 0}
    r = {"agency_truth": {k: boot(d["trip"][m], e0[m], e1[m]) for k, m in sel.items()}}
    g = np.isfinite(d["ygps"])
    r["gps_truth"] = {k: boot(d["trip"][m & g], np.abs(d["ygps"][m & g]), np.abs(d["ygps"] - corr)[m & g]) for k, m in sel.items()}
    both = g & (np.abs(d["ygps"] - y) <= 0.5)
    r["both_truths_agree_30s"] = {k: boot(d["trip"][m & both], e0[m & both], e1[m & both]) for k, m in sel.items()}
    r["by_horizon"] = []
    for a, b in zip(BANDS, BANDS[1:]):
        m = (h >= a) & (h < b)
        if m.any():
            r["by_horizon"].append({"from": int(a), "to": int(b), **{k: v for k, v in boot(d["trip"][m], e0[m], e1[m], 500).items()}})
    m = sel["10min"]
    r["rider_view_10min"] = {name: {"within_1_min_pct": round(100 * float((np.abs(z) <= 1).mean()), 1),
                                    "within_2_min_pct": round(100 * float((np.abs(z) <= 2).mean()), 1),
                                    "p90_error_min": round(float(np.percentile(np.abs(z), 90)), 2),
                                    "bus_came_2min_before_eta_pct": round(100 * float((z < -2).mean()), 1)}
                             for name, z in (("official", y[m]), ("ours", (y - corr)[m]))}
    if train_ref is not None:
        bt = band(train_ref["h"])
        md = np.array([np.median(train_ref["y"][bt == i]) for i in range(len(BANDS) - 1)])
        cur = (d["X"][:, FEATURES.index("next_delay")] * 60 + d["sched"] - d["official"]) / 60  # schedule + current delay
        r["baselines_10min_mae"] = {"official": round(float(e0[m].mean()), 3),
                                    "official + constant offset": round(float(np.abs(y - np.median(train_ref["y"]))[m].mean()), 3),
                                    "official + offset per horizon": round(float(np.abs(y - md[band(h)])[m].mean()), 3),
                                    "schedule + current delay": round(float(np.abs(y - cur)[m].mean()), 3),
                                    "ours": round(float(e1[m].mean()), 3)}
    if lo is not None:
        inside = (y >= lo) & (y <= hi)
        r["range_80"] = {"coverage_pct": round(100 * float(inside.mean()), 1), "median_width_min": round(float(np.median(hi - lo)), 2),
                         "by_horizon": [{"from": int(a), "to": int(b), "coverage_pct": round(100 * float(inside[q].mean()), 1),
                                         "median_width_min": round(float(np.median((hi - lo)[q])), 2)}
                                        for a, b in zip(BANDS, BANDS[1:]) if (q := (h >= a) & (h < b)).any()]}
    return r


def run_model(m: dict, d: dict, chunk=20000):
    """(correction, low, high) in minutes relative to the official ETA."""
    X, h = full(d, m["habits"]), d["h"]
    f = lambda k: np.concatenate([predict(m[k], X[i:i + chunk]) for i in range(0, len(X), chunk)])
    c, w = f("point"), m["widen"][band(h)]
    lo, hi = f("q10") - w, f("q90") + w
    return c, np.minimum(lo, c), np.maximum(hi, c)


def save(boosters: dict, widen, hab: Habits, path=MODEL, info=None):
    z = {f"{n}.{k}": v for n, b in boosters.items() for k, v in flatten(b).items()}
    np.savez_compressed(path, widen=np.array(widen), features=np.array(COLUMNS), info=np.array(json.dumps(info or {})), **z, **hab.arrays())


def load_model(path=MODEL) -> dict:
    z = np.load(path)
    assert list(z["features"]) == COLUMNS, "model and feature code disagree"
    m = {"widen": z["widen"], "info": json.loads(str(z["info"])), "habits": Habits.load(z)}
    for k in z.files:
        if "." in k and not k.startswith("habit."):
            a, b = k.split(".")
            m.setdefault(a, {})[b] = z[k]
    return m


def pipeline(days: list[str], rows=2_400_000):
    """({point, q10, q90}, range adjustment, habits, the last day's rows) from these days."""
    size = {x: int(np.load(OUT / f"{x}.npz", mmap_mode="r")["t0"].shape[0]) for x in days}
    D = [load(x, min(1.0, 1.1 * rows / sum(size.values())), seed=i) for i, x in enumerate(days)]
    X = [full(d, habits([o for o in D if o is not d] or [d])) for d in D]  # a row's own day is left out of its habits
    cat = lambda v, n=len(days): np.concatenate(v[:n])
    y, h = [d["y"] for d in D], D[-1]["h"]
    b = {"point": fit(cat(X), cat(y), POINT, 300)}
    early = max(1, len(days) - 1)  # the ranges are fitted on all but the last day and adjusted on that one
    for n, a in (("q10", .1), ("q90", .9)):
        b[n] = fit(cat(X, early)[::2], cat(y, early)[::2], {**QUANT, "quantile_alpha": a}, 120)
    lo, hi = b["q10"].inplace_predict(X[-1]), b["q90"].inplace_predict(X[-1])
    return b, conformal(lo, hi, D[-1]["y"], h), habits(D), D[-1]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--score", metavar="DAY")
    ap.add_argument("--days", default="20261201,20261202,20261214,20261226,20261227,20261228,20261229", help="last one is the test day")
    ap.add_argument("--holdout", metavar="FILE", help="only train on --days and save there: a model for judging later days")
    a = ap.parse_args(argv)
    t = time.time()
    if a.score:
        m, d = load_model(), resolvable(load(a.score))
        assert a.score not in m["info"]["trained_on"], "the frozen model has seen that day"
        r = evaluate(d, *run_model(m, d))
        res = json.loads(RESULTS.read_text())
        res.setdefault("prospective", {})[a.score] = {"model": m["info"], "archive_hours": round(float(np.ptp(d["t0"])) / 3600, 1), **r}
        RESULTS.write_text(json.dumps(res, indent=1))
        print(json.dumps({k: r[k] for k in ("agency_truth", "gps_truth", "rider_view_10min")}, indent=1), r["range_80"]["coverage_pct"])
        return
    days = a.days.split(",")
    if a.holdout:
        b, widen, hab, _ = pipeline(days)
        save(b, widen, hab, a.holdout, {"trained_on": days})
        print("trained on", days, f"{time.time() - t:.0f}s")
        return
    early, test = days[:-1], days[-1]
    b, widen, hab, ref = pipeline(early)
    d = resolvable(load(test))
    X = full(d, hab)
    c = b["point"].inplace_predict(X)
    w = np.array(widen)[band(d["h"])]
    lo, hi = np.minimum(b["q10"].inplace_predict(X) - w, c), np.maximum(b["q90"].inplace_predict(X) + w, c)
    r = evaluate(d, c, lo, hi, ref)
    imp = b["point"].get_score(importance_type="total_gain")
    tot = sum(imp.values())
    r["importance_pct"] = {COLUMNS[int(k[1:])]: round(100 * v / tot, 1) for k, v in sorted(imp.items(), key=lambda x: -x[1])[:12]}
    print(json.dumps({k: v for k, v in r.items() if k != "by_horizon"}, indent=1), f"{time.time() - t:.0f}s", flush=True)
    keep = {k: v[:4000] for k, v in d.items() if k != "sums"}
    del d, X
    # production: same recipe with every archived day; ranges adjusted on the newest one
    b, widen, hab, _ = pipeline(days)
    info = {"trained_on": days, "calibrated_on": test, "exported": time.strftime("%Y-%m-%d"), "features": len(COLUMNS),
            "trees": sum(x.num_boosted_rounds() for x in b.values())}
    save(b, widen, hab, info=info)
    m = load_model()
    X = full(keep, m["habits"])
    gap = max(float(np.abs(predict(m[k], X) - b[k].inplace_predict(X)).max()) for k in b)
    assert gap < 1e-3, f"numpy trees disagree with XGBoost by {gap}"
    old = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    RESULTS.write_text(json.dumps({"test_day": test, "trained_on": early, "features": COLUMNS, "test": r, "production_model": info,
                                   "numpy_vs_xgboost_max_gap_min": gap, "prospective": old.get("prospective", {})}, indent=1))
    print(info, "parity gap", gap, "kb", MODEL.stat().st_size // 1024, f"{time.time() - t:.0f}s")


if __name__ == "__main__":
    main()
