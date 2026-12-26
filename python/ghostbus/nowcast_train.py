"""Train, validate and export the single-snapshot arrival model.

Protocol (choices were made on rolling folds inside the first two days only):
  point       XGBoost on the error of the official ETA, absolute-error loss
  range       10th/90th-percentile models trained on day 1, then widened or narrowed per
              horizon band on day 2 so that ~80% of arrivals land inside (conformalized
              quantile regression); the test day plays no part in this
  test        a later day never used for training, tuning or calibration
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
from .nowcast import FEATURES
from .nowcast_data import OUT
from .trees import flatten, predict

BANDS = np.array([0, 2, 5, 10, 15, 20, 30.01])  # minutes ahead (official ETA)
MODEL = DATA / "models" / "nowcast.npz"
RESULTS = DATA / "eval" / "nowcast_metrics.json"
POINT = dict(objective="reg:absoluteerror", max_depth=8, eta=.05, subsample=.8, colsample_bytree=.7, min_child_weight=60)
QUANT = dict(objective="reg:quantileerror", max_depth=6, eta=.08, subsample=.8, colsample_bytree=.7, min_child_weight=100)


def load(day: str, frac: float = 1.0, seed: int = 0, truth: str = "agency") -> dict:
    z = np.load(OUT / f"{day}.npz")
    t0 = z["t0"]
    i = np.nonzero(np.isfinite(z[truth]) & (z[truth] >= t0))[0]
    if frac < 1:
        i = np.sort(np.random.default_rng(seed).choice(i, int(len(i) * frac), replace=False))
    d = {k: z[k][i] for k in ("t0", "official", "sched", "agency", "gps", "trip", "route", "X")}
    d["y"] = ((d["agency"] - d["official"]) / 60).astype(np.float32)
    d["ygps"] = ((d["gps"] - d["official"]) / 60).astype(np.float32)
    d["h"] = (d["official"] - d["t0"]) / 60
    return d


def resolvable(d: dict, margin_s: int = 900) -> dict:
    """Drop predictions whose stop was due less than 15 min before the archive ends. A bus still on its
    way then has no recorded arrival, so keeping them would favour buses that came early."""
    keep = d["official"] <= d["t0"].max() - margin_s
    return {k: v[keep] for k, v in d.items()}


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


def run_model(m: dict, X, h, chunk=20000):
    """(correction, low, high) in minutes relative to the official ETA."""
    f = lambda k: np.concatenate([predict(m[k], X[i:i + chunk]) for i in range(0, len(X), chunk)])
    c, w = f("point"), m["widen"][band(h)]
    lo, hi = f("q10") - w, f("q90") + w
    return c, np.minimum(lo, c), np.maximum(hi, c)


def save(boosters: dict, widen, path=MODEL, info=None):
    z = {f"{n}.{k}": v for n, b in boosters.items() for k, v in flatten(b).items()}
    np.savez_compressed(path, widen=np.array(widen), features=np.array(FEATURES), info=np.array(json.dumps(info or {})), **z)


def load_model(path=MODEL) -> dict:
    z = np.load(path)
    assert list(z["features"]) == FEATURES, "model and feature code disagree"
    m = {"widen": z["widen"], "info": json.loads(str(z["info"]))}
    for k in z.files:
        if "." in k:
            a, b = k.split(".")
            m.setdefault(a, {})[b] = z[k]
    return m


def pipeline(point_days, q_days, cal_day, cap=1_200_000):
    cat = lambda ds: {k: np.concatenate([d[k] for d in ds]) for k in ("X", "y", "h")}
    def some(days, n):
        ds = [load(x, .35, seed=i) for i, x in enumerate(days)]
        d = cat(ds)
        if len(d["y"]) > n:
            i = np.random.default_rng(3).choice(len(d["y"]), n, replace=False)
            d = {k: v[i] for k, v in d.items()}
        return d
    P, Q, C = some(point_days, 2 * cap), some(q_days, cap), load(cal_day, .2, seed=9)
    b = {"point": fit(P["X"], P["y"], POINT, 250)}
    for n, a in (("q10", .1), ("q90", .9)):
        b[n] = fit(Q["X"], Q["y"], {**QUANT, "quantile_alpha": a}, 120)
    lo, hi = b["q10"].inplace_predict(C["X"]), b["q90"].inplace_predict(C["X"])
    return b, conformal(lo, hi, C["y"], C["h"]), P


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--score", metavar="DAY")
    ap.add_argument("--days", default="20261201,20261202,20261214", help="last one is the test day")
    a = ap.parse_args(argv)
    t = time.time()
    if a.score:
        m, d = load_model(), resolvable(load(a.score))
        assert a.score not in m["info"]["trained_on"], "the frozen model has seen that day"
        r = evaluate(d, *run_model(m, d["X"], d["h"]))
        res = json.loads(RESULTS.read_text())
        res.setdefault("prospective", {})[a.score] = {"model": m["info"], "archive_hours": round(float(np.ptp(d["t0"])) / 3600, 1), **r}
        RESULTS.write_text(json.dumps(res, indent=1))
        print(json.dumps({k: r[k] for k in ("agency_truth", "gps_truth", "rider_view_10min")}, indent=1), r["range_80"]["coverage_pct"])
        return
    days = a.days.split(",")
    early, test = days[:-1], days[-1]
    b, widen, ref = pipeline(early, early[:1], early[-1])
    d = resolvable(load(test))
    c = b["point"].inplace_predict(d["X"])
    w = np.array(widen)[band(d["h"])]
    lo, hi = np.minimum(b["q10"].inplace_predict(d["X"]) - w, c), np.maximum(b["q90"].inplace_predict(d["X"]) + w, c)
    r = evaluate(d, c, lo, hi, ref)
    imp = b["point"].get_score(importance_type="total_gain")
    tot = sum(imp.values())
    r["importance_pct"] = {FEATURES[int(k[1:])]: round(100 * v / tot, 1) for k, v in sorted(imp.items(), key=lambda x: -x[1])[:12]}
    print(json.dumps({k: v for k, v in r.items() if k != "by_horizon"}, indent=1), f"{time.time() - t:.0f}s", flush=True)
    # production: same recipe with every archived day; ranges calibrated on the newest one
    b, widen, _ = pipeline(days, early, test)
    info = {"trained_on": days, "calibrated_on": test, "exported": time.strftime("%Y-%m-%d"), "features": len(FEATURES),
            "trees": sum(x.num_boosted_rounds() for x in b.values())}
    save(b, widen, info=info)
    m, X = load_model(), d["X"][:4000]
    gap = max(float(np.abs(predict(m[k], X) - b[k].inplace_predict(X)).max()) for k in b)
    assert gap < 1e-3, f"numpy trees disagree with XGBoost by {gap}"
    old = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    RESULTS.write_text(json.dumps({"test_day": test, "trained_on": early, "features": FEATURES, "test": r, "production_model": info,
                                   "numpy_vs_xgboost_max_gap_min": gap, "prospective": old.get("prospective", {})}, indent=1))
    print(info, "parity gap", gap, "kb", MODEL.stat().st_size // 1024, f"{time.time() - t:.0f}s")


if __name__ == "__main__":
    main()
