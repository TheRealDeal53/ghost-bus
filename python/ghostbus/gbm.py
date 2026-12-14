"""Gradient-boosted arrival correction with rolling-origin validation and SHAP.

The model (XGBoost) predicts how wrong the official ETA will be, from what is known
at prediction time: the official ETA itself, our GPS map-matched Kalman state
(lateness, trend, uncertainty, speed), distance and horizon to the stop, time of day
and camera-incident flags. Final ETA = official + predicted correction.

Validation never looks ahead:
  * rolling origin: samples are ordered by prediction time and cut into folds; each
    fold trains on everything before it (expanding window), with a 30-minute embargo
    and no trip appearing on both sides
  * final test: a later, separate service day the model never saw (train on the
    earlier days, score on the last one)
Scored at a fixed horizon (official ETA 9-11 min ahead) and over all horizons.
SHAP (TreeExplainer) explains the largest remaining errors.

  python -m ghostbus.gbm [--samples data/eval/full] [--horizon 10]
Writes data/models/gbm.json, data/eval/gbm_metrics.json.
"""
from __future__ import annotations

import argparse
import json
import time

import numpy as np
import pandas as pd

from . import DATA

FEATURES = ["h_official_min", "h_sched_min", "L0_min", "trend0", "speed", "kf_sd_min", "incident_min",
            "dist_km", "hour_sin", "hour_cos", "ours_minus_official_min", "official_minus_sched_min",
            "stop_idx", "camera_incident"]
EMBARGO_S = 30 * 60


def build(samples: str) -> pd.DataFrame:
    df = pd.read_pickle(samples + ".pkl")
    X = np.load(samples + "_X.npy")
    # predict.features(): [h/600, L/300, Ldot, speed/10, sin, cos, sd/60, incident_min, dist/5000]
    f = pd.DataFrame({
        "h_official_min": (df.official - df.t0) / 60.0,
        "h_sched_min": X[:, 0] * 10.0,
        "L0_min": X[:, 1] * 5.0,
        "trend0": X[:, 2],
        "speed": X[:, 3] * 10.0,
        "hour_sin": X[:, 4], "hour_cos": X[:, 5],
        "kf_sd_min": X[:, 6],
        "incident_min": X[:, 7],
        "dist_km": X[:, 8] * 5.0,
        "ours_minus_official_min": (df.ours - df.official) / 60.0,
        # official ETA vs the schedule at that stop: ours_flat = scheduled time + current lateness
        "official_minus_sched_min": (df.official - (df.ours_flat - df.L0)) / 60.0,
        "stop_idx": df.stop_idx.astype(float),  # stops since the trip start (known at t0)
        "camera_incident": df.camera_incident.astype(float),
    })
    out = pd.concat([df[["trip", "service_date", "route", "t0", "official", "ours", "actual"]], f], axis=1)
    out["target"] = out.actual - out.official
    return out[np.isfinite(out[FEATURES]).all(axis=1) & np.isfinite(out.target)].reset_index(drop=True)


def _fit(train: pd.DataFrame, seed: int = 0):
    import xgboost as xgb
    m = xgb.XGBRegressor(n_estimators=400, max_depth=7, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8,
                         min_child_weight=50, objective="reg:absoluteerror", tree_method="hist",
                         n_jobs=-1, random_state=seed)
    m.fit(train[FEATURES], train.target)
    return m


def _score(d: pd.DataFrame, pred_corr: np.ndarray) -> dict:
    ours = d.official.to_numpy() + pred_corr
    off_err = np.abs(d.official - d.actual).to_numpy()
    gbm_err = np.abs(ours - d.actual.to_numpy())
    return {"n": int(len(d)), "trips": int(len(d[["trip", "service_date"]].drop_duplicates())),
            "mae_official_min": round(float(off_err.mean()) / 60, 3), "mae_gbm_min": round(float(gbm_err.mean()) / 60, 3),
            "p90_official_min": round(float(np.percentile(off_err, 90)) / 60, 3),
            "p90_gbm_min": round(float(np.percentile(gbm_err, 90)) / 60, 3),
            "improvement_pct": round(100 * (1 - gbm_err.mean() / off_err.mean()), 1)}


def _at_horizon(d: pd.DataFrame, h: float) -> pd.Series:
    return (d.h_official_min >= h - 1) & (d.h_official_min < h + 1)


def rolling(d: pd.DataFrame, folds: int, horizon: float, max_train: int) -> list[dict]:
    d = d.sort_values("t0").reset_index(drop=True)
    edges = np.quantile(d.t0, np.linspace(0, 1, folds + 2))
    out = []
    for k in range(1, folds + 1):
        lo, hi = edges[k], edges[k + 1]
        test = d[(d.t0 >= lo) & (d.t0 < hi)]
        train = d[d.t0 < lo - EMBARGO_S]
        train = train[~train.set_index(["trip", "service_date"]).index.isin(test.set_index(["trip", "service_date"]).index)]
        if len(train) > max_train:
            train = train.sample(max_train, random_state=k)
        m = _fit(train, k)
        corr = m.predict(test[FEATURES])
        h = _at_horizon(test, horizon).to_numpy()
        out.append({"fold": k, "train_rows": int(len(train)), "test_from": int(lo), "test_to": int(hi),
                    "all": _score(test, corr), f"h{horizon:g}": _score(test[h], corr[h])})
    return out


def explain(m, test: pd.DataFrame, corr: np.ndarray, top_pct: float = 1.0, n_bg: int = 20000) -> dict:
    import shap
    err = np.abs(test.official.to_numpy() + corr - test.actual.to_numpy())
    cut = np.percentile(err, 100 - top_pct)
    worst = test[err >= cut]
    rest = test[err < cut].sample(min(n_bg, int((err < cut).sum())), random_state=0)
    ex = shap.TreeExplainer(m)
    sw, sr = np.abs(ex.shap_values(worst[FEATURES])), np.abs(ex.shap_values(rest[FEATURES]))
    imp = pd.DataFrame({"feature": FEATURES, "mean_abs_shap_worst_s": sw.mean(0), "mean_abs_shap_typical_s": sr.mean(0)})
    imp["ratio"] = imp.mean_abs_shap_worst_s / imp.mean_abs_shap_typical_s.clip(lower=1e-6)
    imp = imp.sort_values("mean_abs_shap_worst_s", ascending=False)
    return {"worst_pct": top_pct, "worst_error_cut_min": round(float(cut) / 60, 2), "n_worst": int(len(worst)),
            "worst_routes": worst.route.value_counts().head(5).to_dict(),
            "worst_camera_incident_share": round(float(worst.camera_incident.mean()), 3),
            "typical_camera_incident_share": round(float(rest.camera_incident.mean()), 3),
            "features": [{k: (round(float(v), 2) if not isinstance(v, str) else v) for k, v in r.items()}
                         for r in imp.to_dict("records")]}


def run(samples: str, horizon: float, folds: int, max_train: int) -> dict:
    t0 = time.time()
    d = build(samples)
    days = sorted(d.service_date.unique())
    res = {"samples": int(len(d)), "trips": int(len(d[["trip", "service_date"]].drop_duplicates())),
           "service_dates": days, "horizon_min": horizon, "features": FEATURES}
    # rolling-origin validation over the earlier days
    early = d[d.service_date != days[-1]]
    res["rolling"] = rolling(early, folds, horizon, max_train)
    hk = f"h{horizon:g}"
    res["rolling_summary"] = {
        "official_min": round(float(np.mean([f[hk]["mae_official_min"] for f in res["rolling"]])), 3),
        "gbm_min": round(float(np.mean([f[hk]["mae_gbm_min"] for f in res["rolling"]])), 3),
        "folds_improved": sum(f[hk]["mae_gbm_min"] < f[hk]["mae_official_min"] for f in res["rolling"]),
        "folds": folds}
    # final: train on earlier days, test on the last (unseen) day
    test = d[d.service_date == days[-1]]
    train = early[early.t0 < test.t0.min() - EMBARGO_S]
    if len(train) > max_train:
        train = train.sample(max_train, random_state=0)
    m = _fit(train)
    corr = m.predict(test[FEATURES])
    h = _at_horizon(test, horizon).to_numpy()
    res["final_test"] = {"train_rows": int(len(train)), "test_day": days[-1],
                         "all": _score(test, corr), hk: _score(test[h], corr[h]),
                         "camera_incident": _score(test[test.camera_incident > 0], corr[(test.camera_incident > 0).to_numpy()])
                         if (test.camera_incident > 0).any() else None}
    res["shap"] = explain(m, test, corr)
    res["seconds"] = round(time.time() - t0, 1)
    (DATA / "models").mkdir(parents=True, exist_ok=True)
    m.save_model(str(DATA / "models" / "gbm.json"))
    (DATA / "eval" / "gbm_metrics.json").write_text(json.dumps(res, indent=1))
    return res


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--samples", default=str(DATA / "eval" / "full"))
    ap.add_argument("--horizon", type=float, default=10.0)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--max-train", type=int, default=1_500_000)
    a = ap.parse_args(argv)
    r = run(a.samples, a.horizon, a.folds, a.max_train)
    print(json.dumps({k: r[k] for k in ("samples", "trips", "service_dates", "rolling_summary", "final_test")}, indent=1))
    print("SHAP (largest 1% of errors):", [(f["feature"], f["mean_abs_shap_worst_s"]) for f in r["shap"]["features"][:5]])


if __name__ == "__main__":
    main()
