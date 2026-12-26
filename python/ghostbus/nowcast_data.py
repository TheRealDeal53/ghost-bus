"""Build the training/evaluation table for the single-snapshot model from the raw archive.

One row = one official prediction (trip, future stop, poll time) with the features of
nowcast.py and TWO independent ground truths for when the bus arrived:
  agency  the arrival time the agency's own system recorded, which the feed keeps
          publishing for the last stops passed (last value seen after the bus moved on)
  gps     when our map-matched GPS trajectory reached the stop
Features read only the snapshot at t0; both truths are gathered from later snapshots.

  python -m ghostbus.nowcast_data [--day 20261214] [--workers 6]   -> data/eval/nowcast/<day>.npz
"""
from __future__ import annotations

import argparse
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from . import DATA
from .nowcast import buses_in, context, features, parse
from .realtime import archive_snapshots, load_snapshot
from .schedpack import Pack

OUT = DATA / "eval" / "nowcast"
LOOKAHEAD_S = 45 * 60
STEP = 2  # score every 2nd poll (one a minute)
_pack = None


def gps_arrivals(traj, dist, max_gap=150.0):
    """First time the trajectory reaches 30 m before each stop (interpolated between fixes)."""
    ts, s = np.array([x[0] for x in traj], float), np.maximum.accumulate([x[1] for x in traj])
    out = np.full(len(dist), np.nan)
    if len(ts) < 2:
        return out
    target = dist - 30
    j = np.searchsorted(s, target, "left")
    ok = (j > 0) & (j < len(s))
    a, b = j[ok] - 1, j[ok]
    f = (target[ok] - s[a]) / np.maximum(s[b] - s[a], 1e-9)
    out[ok] = np.where(ts[b] - ts[a] <= max_gap, ts[a] + f * (ts[b] - ts[a]), np.nan)
    return out


def chunk(args):
    global _pack
    stamps, n_score = args
    if _pack is None:
        _pack = Pack(DATA / "models" / "schedpack.npz")
    rows, X, traj, rec = [], [], {}, {}
    for i, t in enumerate(stamps):
        try:
            _, now, veh, ups = parse(*load_snapshot(t))
        except Exception:
            continue
        bs = buses_in(_pack, now, veh, ups)
        for key, b in bs.items():
            v_ts = b.now - b.report_age
            tr = traj.setdefault(key, [])
            if b.off_route < 150 and (not tr or v_ts > tr[-1][0]):
                tr.append((v_ts, b.s))
            for k in np.nonzero(np.isfinite(b.eta[:b.cur]) & (b.eta[:b.cur] <= now))[0]:
                rec[(key, int(k))] = b.eta[k]
        if i < n_score and i % STEP == 0:
            ctx = context(list(bs.values()))
            for key, b in bs.items():
                ks, x = features(b, ctx)
                for k in ks:
                    rows.append((key, int(k), now, b.eta[k], b.sched[k], b.trip.route, len(b.trip.dist)))
                X.append(x)
    gps = {key: gps_arrivals(tr, _pack.trip(key[0]).dist) for key, tr in traj.items()}
    n = len(rows)
    return {"X": np.concatenate(X) if X else np.empty((0, 1), np.float32),
            "trip": np.array([r[0][0] for r in rows]), "day": np.array([r[0][1] for r in rows]),
            "k": np.array([r[1] for r in rows], np.int16), "t0": np.array([r[2] for r in rows], np.int64),
            "official": np.array([r[3] for r in rows]), "sched": np.array([r[4] for r in rows]), "route": np.array([r[5] for r in rows]),
            "agency": np.array([rec.get((r[0], r[1]), np.nan) for r in rows], float).reshape(n),
            "gps": np.array([gps[r[0]][r[1]] for r in rows], float).reshape(n)}


def build(day: str, workers: int, start=None, end=None, out=None) -> dict:
    ts = [t for t in archive_snapshots(start=start, end=end) if time.strftime("%Y%m%d", time.localtime(t)) == day]
    size, jobs = 60, []
    for a in range(0, len(ts), size):
        z = [t for t in ts[a:a + size + 200] if t <= ts[min(a + size, len(ts)) - 1] + LOOKAHEAD_S]
        jobs.append((z, min(size, len(ts) - a)))
    with ProcessPoolExecutor(workers) as ex:
        parts = [p for p in ex.map(chunk, jobs) if len(p["t0"])]
    d = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    keep = (np.isfinite(d["agency"]) & (d["agency"] >= d["t0"])) | (np.isfinite(d["gps"]) & (d["gps"] >= d["t0"]))
    d = {k: v[keep] for k, v in d.items()}
    OUT.mkdir(parents=True, exist_ok=True)
    np.savez(out or OUT / f"{day}.npz", **d)
    both = np.isfinite(d["agency"]) & np.isfinite(d["gps"])
    return {"day": day, "snapshots": len(ts), "rows": len(keep), "with_truth": int(keep.sum()), "both_truths": int(both.sum()),
            "truth_gap_median_s": round(float(np.median((d["agency"] - d["gps"])[both])), 1),
            "truths_within_30s": round(float(np.mean(np.abs((d["agency"] - d["gps"])[both]) <= 30)), 3)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--day", action="append")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args(argv)
    for day in a.day or sorted(p.name for p in (DATA / "raw").iterdir() if p.is_dir()):
        t = time.time()
        print(build(day, a.workers), f"{time.time() - t:.0f}s", flush=True)


if __name__ == "__main__":
    main()
