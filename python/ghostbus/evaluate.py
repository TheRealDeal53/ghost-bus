"""Replay the raw archive and score arrival predictions against ground truth.

At every sample time t0 we record, for each active trip and each downstream
stop within the horizon:
    official  - the agency's GTFS-rt TripUpdates arrival prediction at t0
    ours      - Predictor (Kalman lateness + trend + incidents [+ model])
    ours_flat - same tracker without the trend term (ablation)
Ground truth is the time the bus's map-matched trajectory reaches the stop,
computed after the replay from later positions (no lookahead at t0).
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

from . import DATA
from .gtfs_static import GTFS
from .predict import Predictor, actual_arrivals
from .realtime import iter_archive, parse_trip_updates, parse_vehicle_positions
from .store import Store

HORIZON_S = 30 * 60
EVAL_DIR = DATA / "eval"


def incident_provider(store: Store):
    rows = store.q("SELECT id, camera_id, kind, lat, lon, start_ts, end_ts, confidence FROM incidents")

    def f(now):
        return [r for r in rows if r["start_ts"] <= now <= (r["end_ts"] or now) + 120]

    return f, rows


def replay(gtfs: GTFS, start=None, end=None, sample_every_s=60, residual=None, use_incidents=True, kf=None):
    inc_fn, inc_rows = incident_provider(Store())
    pred = Predictor(gtfs, incidents=inc_fn if use_incidents else None, residual=residual, keep_finished=True,
                     **(kf or {}))
    recs, feats = [], []
    last_sample = 0
    last_seen: dict[str, int] = {}
    n = 0
    for t, vpb, tub in iter_archive(start=start, end=end):
        n += 1
        _, vps = parse_vehicle_positions(vpb)
        _, preds = parse_trip_updates(tub)
        for v in vps:
            if last_seen.get(v.vehicle) == v.ts:
                continue
            last_seen[v.vehicle] = v.ts
            if v.trip_id:
                pred.observe(v)
        if t - last_sample < sample_every_s:
            continue
        last_sample = t
        for p in preds:
            st = pred.trips.get(p.trip_id)
            if st is None or st.kf is None or t - st.last_ts > 180 or p.canceled or st.start_date != p.start_date:
                continue
            full = pred.predict_state(st, t)
            if full is None:
                continue
            flat = pred.predict_state(st, t, use_trend=False, use_incidents=False, use_model=False)
            off = {s.seq: s.arr for s in p.stops if s.arr}
            X = pred.features(st, t, full["stop_idx"])
            for j, k in enumerate(full["stop_idx"]):
                seq = int(st.sched.stop_seq[k])
                # horizon cut on the *official* ETA so every predictor variant is scored on the same samples
                if seq not in off or off[seq] - t > HORIZON_S:
                    continue
                recs.append((p.trip_id, st.start_date, st.route_id, int(k), seq, t, off[seq], float(full["eta"][j]),
                             float(flat["eta"][j]), float(full["lateness"]), float(full["trend"]),
                             float(full["incident_s"][j]), float(full["model_s"][j])))
                feats.append(X[j])
    cols = ["trip", "service_date", "route", "stop_idx", "stop_seq", "t0", "official", "ours", "ours_flat", "L0", "trend0", "incident_s", "model_s"]
    df = pd.DataFrame(recs, columns=cols)
    df_feats = np.array(feats, dtype=np.float32).reshape(len(feats), -1)
    # ground truth
    states = pred.finished + list(pred.trips.values())
    truth, lat_at = {}, {}
    for st in states:
        for k, a in actual_arrivals(st).items():
            truth[(st.trip_id, st.start_date, k)] = a
            lat_at[(st.trip_id, st.start_date, k)] = a - float(st.stop_time[k])
    keys = list(zip(df.trip, df.service_date, df.stop_idx))
    df["actual"] = [truth.get(k, np.nan) for k in keys]
    df["L_actual"] = [lat_at.get(k, np.nan) for k in keys]
    keep = df.actual.notna() & (df.actual >= df.t0)
    df, df_feats = df[keep].reset_index(drop=True), df_feats[keep.to_numpy()]
    # incident-affected: a camera incident on the trip's shape was active between t0 and arrival
    df["camera_incident"] = False
    if inc_rows and len(df):
        aff = set()
        for st in states:
            for inc in inc_rows:
                along, off = st.shape.project(inc["lat"], inc["lon"])
                if off < 60:
                    aff.add((st.trip_id, st.start_date, inc["start_ts"], inc["end_ts"] or inc["start_ts"] + 600))
        if aff:
            m = np.zeros(len(df), bool)
            for tid, sd, s0, e0 in aff:
                m |= ((df.trip == tid) & (df.service_date == sd)).to_numpy() & (df.t0 <= e0).to_numpy() & (df.actual >= s0).to_numpy()
            df["camera_incident"] = m
    # disruption-affected (outcome-based stratum): bus lost >= 2 min after t0
    df["disrupted"] = (df.L_actual - df.L0) >= 120
    return df, df_feats, n


def metrics(df: pd.DataFrame) -> dict:
    def block(d):
        if len(d) == 0:
            return {"n": 0}
        e = {k: (d[k] - d.actual).abs() for k in ("official", "ours", "ours_flat")}
        out = {"n": int(len(d)), "trips": int(len(d[["trip", "service_date"]].drop_duplicates())) if "service_date" in d else int(d.trip.nunique())}
        for k, v in e.items():
            out[f"mae_{k}_s"] = round(float(v.mean()), 1)
            out[f"p50_{k}_s"] = round(float(v.median()), 1)
        out["improvement_vs_official_pct"] = round(100 * (1 - out["mae_ours_s"] / out["mae_official_s"]), 1)
        return out

    h = (df.actual - df.t0) / 60
    res = {"all": block(df), "camera_incident": block(df[df.camera_incident]), "disrupted": block(df[df.disrupted])}
    for lo, hi in [(0, 5), (5, 10), (10, 20), (20, 30)]:
        res[f"horizon_{lo}-{hi}min"] = block(df[(h >= lo) & (h < hi)])
    return res


def tune(gtfs: GTFS, frac: float = 0.6) -> dict:
    """Grid-search the Kalman trend parameters on the first `frac` of the archive
    timeline; report every setting on the held-out remainder."""
    from .realtime import archive_snapshots

    ts = archive_snapshots()
    cut = ts[int(len(ts) * frac)]
    grid = [{"kf_q": q, "trend_tau": tau} for q in (1e-6, 5e-6, 2e-5, 1e-4) for tau in (300.0, 600.0, 1200.0)]
    rows = []
    for g in grid:
        df, _, _ = replay(gtfs, kf=g)
        tr, te = df[df.t0 <= cut], df[df.t0 > cut]
        mae = lambda d, k: float((d[k] - d.actual).abs().mean())
        rows.append({**g, "train_mae_ours": mae(tr, "ours"), "test_mae_ours": mae(te, "ours"),
                     "test_mae_official": mae(te, "official"), "test_mae_flat": mae(te, "ours_flat"),
                     "train_n": len(tr), "test_n": len(te)})
        print(rows[-1], flush=True)
    best = min(rows, key=lambda r: r["train_mae_ours"])
    out = {"cut_ts": cut, "grid": rows, "selected_on_train": best}
    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    (EVAL_DIR / "kf_tuning.json").write_text(json.dumps(out, indent=1))
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tune", action="store_true", help="grid-search Kalman trend parameters (time split)")
    ap.add_argument("--kf-q", type=float, default=None)
    ap.add_argument("--trend-tau", type=float, default=None)
    ap.add_argument("--model", help="residual model path (forecast.py output)")
    ap.add_argument("--start", type=int)
    ap.add_argument("--end", type=int)
    ap.add_argument("--save", default=str(EVAL_DIR / "samples"))
    a = ap.parse_args(argv)
    gtfs = GTFS()
    if a.tune:
        print(json.dumps(tune(gtfs)["selected_on_train"], indent=1))
        return
    kf = {}
    if a.kf_q is not None:
        kf["kf_q"] = a.kf_q
    if a.trend_tau is not None:
        kf["trend_tau"] = a.trend_tau
    residual = None
    if a.model:
        from .forecast import load_residual

        residual = load_residual(a.model)
    t0 = time.time()
    df, X, n = replay(gtfs, a.start, a.end, residual=residual, kf=kf)
    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    df.to_pickle(a.save + ".pkl")
    np.save(a.save + "_X.npy", X)
    m = metrics(df)
    m["snapshots"] = n
    m["replay_s"] = round(time.time() - t0, 1)
    Path(a.save + "_metrics.json").write_text(json.dumps(m, indent=1))
    print(json.dumps(m, indent=1))


if __name__ == "__main__":
    main()
