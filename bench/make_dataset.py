"""Benchmark dataset: real King County Metro vehicle traces from data/ghostdb,
replayed with time shifts to reach benchmark scale.

Each copy k shifts every timestamp by k * span (span = archive duration rounded
up to the minute), so the result is a continuous timeline of real movement
patterns, routes, delays and GPS noise. Writes CSV (header:
ts_ms,vehicle,route,trip,lat,lon,speed,bearing,delay,stop_seq).
"""
import argparse
import math
import sys
import time

from ghostbus.db import GhostDB

ap = argparse.ArgumentParser()
ap.add_argument("--db", default="data/ghostdb")
ap.add_argument("--out", default="bench/positions.csv")
ap.add_argument("--rows", type=int, default=30_000_000)
a = ap.parse_args()

with GhostDB(a.db) as db:
    base = db.query("SELECT ts, vehicle, route, trip, lat, lon, speed, bearing, delay, stop_seq FROM positions ORDER BY ts").rows
if not base:
    sys.exit("no rows in source DB")
t0, t1 = base[0][0], base[-1][0]
span = math.ceil((t1 - t0 + 60_000) / 60_000) * 60_000
copies = math.ceil(a.rows / len(base))
fmt = lambda v: "" if v is None else (repr(v) if isinstance(v, float) else str(v))
start = time.time()
with open(a.out, "w") as f:
    f.write("ts_ms,vehicle,route,trip,lat,lon,speed,bearing,delay,stop_seq\n")
    n = 0
    for k in range(copies):
        shift = k * span
        lines = []
        for ts, v, r, tr, la, lo, sp, br, d, s in base:
            lines.append(f"{ts + shift},{v},{r},{tr or ''},{la!r},{lo!r},{fmt(sp)},{fmt(br)},{fmt(d)},{fmt(s)}\n")
            n += 1
            if n >= a.rows:
                break
        f.writelines(lines)
        if n >= a.rows:
            break
print(f"{n} rows from {len(base)} real positions x {copies} time-shifted copies "
      f"({span / 3.6e6:.2f} h each, {copies * span / 8.64e7:.1f} days) in {time.time() - start:.0f}s -> {a.out}")
