"""GhostDB vs PostgreSQL 15 on identical data and equivalent queries.

  1. load bench/positions.csv into both (timed); report on-disk size
  2. check that every query returns the same answer in both engines
  3. time each query: 1 warm-up + N runs, median, through each engine's Python client
PostgreSQL gets a (route, ts) B-tree index, VACUUM ANALYZE, parallel workers,
and is timed with JIT on and off; the faster of the two is reported.
"""
import argparse
import json
import os
import math
import statistics
import subprocess
import time
from pathlib import Path

import psycopg

from ghostbus.db import GhostDB

ROOT = Path(__file__).resolve().parents[1]
ap = argparse.ArgumentParser()
ap.add_argument("--csv", default=str(ROOT / "bench" / "positions.csv"))
ap.add_argument("--gdb", default=str(ROOT / "bench" / "gdb"))
ap.add_argument("--pg", default="host=localhost port=54329 user=ghost dbname=ghostbus")
ap.add_argument("--runs", type=int, default=30)
ap.add_argument("--skip-load", action="store_true")
a = ap.parse_args()
res = {"csv_bytes": os.path.getsize(a.csv)}


def du(path):
    return sum(f.stat().st_size for f in Path(path).rglob("*") if f.is_file())


# ------------------------------------------------------------------ load
if not a.skip_load:
    subprocess.run(["rm", "-rf", a.gdb], check=True)
    t = time.time()
    out = subprocess.run([str(ROOT / "engine/build/ghostdb_shell"), a.gdb, "--load", a.csv], capture_output=True, text=True, check=True)
    res["ghostdb_load_s"] = round(time.time() - t, 1)
    print(out.stdout)
    with psycopg.connect(a.pg, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS positions")
        c.execute("""CREATE TABLE positions (ts bigint, vehicle text, route text, trip text, lat double precision,
                     lon double precision, speed double precision, bearing double precision, delay int, stop_seq int)""")
        t = time.time()
        c.execute(f"COPY positions FROM '{a.csv}' WITH (FORMAT csv, HEADER true)")
        res["pg_copy_s"] = round(time.time() - t, 1)
        t = time.time()
        c.execute("CREATE INDEX positions_route_ts ON positions (route, ts)")
        c.execute("CREATE INDEX positions_ts ON positions (ts)")
        res["pg_index_s"] = round(time.time() - t, 1)
        t = time.time()
        c.execute("VACUUM ANALYZE positions")
        res["pg_vacuum_analyze_s"] = round(time.time() - t, 1)
with psycopg.connect(a.pg, autocommit=True) as c:
    res["pg_table_bytes"] = c.execute("SELECT pg_table_size('positions')").fetchone()[0]
    res["pg_total_bytes"] = c.execute("SELECT pg_total_relation_size('positions')").fetchone()[0]
    rows = c.execute("SELECT count(*), min(ts), max(ts) FROM positions").fetchone()
    top_route = c.execute("SELECT route FROM positions GROUP BY route ORDER BY count(*) DESC LIMIT 1").fetchone()[0]
res["rows"], tmin, tmax = rows
db = GhostDB(a.gdb)
st = db.stats()
res["ghostdb_bytes_on_disk"] = du(a.gdb)
res["ghostdb_encoded_bytes"] = st["encoded_bytes"]
res["ghostdb_column_bytes_per_row"] = {k: round(v / st["sealed_rows"], 3) for k, v in st["column_bytes"].items()}

# ------------------------------------------------------------------ queries
H, D = 3_600_000, 86_400_000
day0, two_h = tmax - D, tmax - 2 * H
Q = [
    ("late positions per route, last 2 h",
     f"SELECT route, count(*) FROM positions WHERE ts BETWEEN {two_h} AND {tmax} AND delay > 300 GROUP BY route ORDER BY count(*) DESC LIMIT 10",
     f"SELECT route, count(*) FROM positions WHERE ts BETWEEN {two_h} AND {tmax} AND delay > 300 GROUP BY route ORDER BY count(*) DESC LIMIT 10"),
    ("one route, last 24 h: avg/max delay",
     f"SELECT avg(delay), max(delay), count(*) FROM positions WHERE route = '{top_route}' AND ts BETWEEN {day0} AND {tmax}",
     f"SELECT avg(delay), max(delay), count(*) FROM positions WHERE route = '{top_route}' AND ts BETWEEN {day0} AND {tmax}"),
    ("worst routes by avg delay, all data",
     "SELECT route, avg(delay) AS d FROM positions GROUP BY route ORDER BY d DESC LIMIT 10",
     "SELECT route, avg(delay) AS d FROM positions GROUP BY route ORDER BY d DESC LIMIT 10"),
    ("buses >= 10 min late, last 15 min",
     f"SELECT route, vehicle, max(delay) AS d FROM positions WHERE ts >= {tmax - 15 * 60000} AND delay >= 600 GROUP BY route, vehicle ORDER BY d DESC LIMIT 20",
     f"SELECT route, vehicle, max(delay) AS d FROM positions WHERE ts >= {tmax - 15 * 60000} AND delay >= 600 GROUP BY route, vehicle ORDER BY d DESC LIMIT 20"),
    ("hourly delay profile, one route, all data",
     f"SELECT bucket(ts, 1h) AS h, avg(delay) FROM positions WHERE route = '{top_route}' GROUP BY h ORDER BY h",
     f"SELECT (ts / 3600000) * 3600000 AS h, avg(delay) FROM positions WHERE route = '{top_route}' GROUP BY 1 ORDER BY 1"),
    ("distinct buses per route, last 24 h",
     f"SELECT route, count_distinct(vehicle) AS n FROM positions WHERE ts BETWEEN {day0} AND {tmax} GROUP BY route ORDER BY n DESC LIMIT 10",
     f"SELECT route, count(DISTINCT vehicle) AS n FROM positions WHERE ts BETWEEN {day0} AND {tmax} GROUP BY route ORDER BY n DESC LIMIT 10"),
    ("count late positions, all data",
     "SELECT count(*) FROM positions WHERE delay > 300",
     "SELECT count(*) FROM positions WHERE delay > 300"),
]


def norm(rows):
    out = []
    for r in rows:
        out.append(tuple(round(float(x), 3) if isinstance(x, float) or (hasattr(x, "is_finite")) else x for x in r))
    return sorted(out, key=repr)


def strip_limit(sql):
    import re
    return re.sub(r"\s+ORDER BY .*$", "", sql)


def timings(fn, runs):
    """1 warm-up, then `runs` timed executions; returns (p50, p95) in ms."""
    fn()
    ts = []
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    return statistics.median(ts), ts[min(len(ts) - 1, math.ceil(0.95 * len(ts)) - 1)]


res["queries"] = []
with psycopg.connect(a.pg, autocommit=True) as c:
    for name, gq, pq in Q:
        # correctness on the un-limited, un-ordered form (avoids tie-order differences)
        g_rows = norm(db.query(strip_limit(gq)).rows)
        p_rows = norm(c.execute(strip_limit(pq)).fetchall())
        same = g_rows == p_rows
        g_ms, g_p95 = timings(lambda: db.query(gq), a.runs)
        p, p95 = {}, {}
        for jit in ("on", "off"):
            c.execute(f"SET jit = {jit}")
            p[jit], p95[jit] = timings(lambda: c.execute(pq).fetchall(), a.runs)
        jit_best = min(p, key=p.get)   # PostgreSQL gets whichever JIT setting is faster
        best, best_p95 = p[jit_best], p95[jit_best]
        plan = c.execute("EXPLAIN " + pq).fetchall()
        r = {"query": name, "ghostql": gq, "sql": pq, "results_match": same, "result_rows": len(g_rows),
             "ghostdb_ms": round(g_ms, 2), "postgres_ms": round(best, 2), "postgres_jit_on_ms": round(p["on"], 2),
             "postgres_jit_off_ms": round(p["off"], 2), "speedup": round(best / g_ms, 1),
             "ghostdb_p95_ms": round(g_p95, 2), "postgres_p95_ms": round(best_p95, 2),
             "p95_speedup": round(best_p95 / g_p95, 1), "postgres_jit": jit_best,
             "postgres_plan": " / ".join(x[0].strip() for x in plan[:3])}
        g_stats = db.query(gq).stats
        r["ghostdb_blocks_skipped"] = f"{g_stats['blocks_skipped']}/{g_stats['blocks_total']}"
        res["queries"].append(r)
        print(f"{name:45s} match={same}  p50 {g_ms:8.2f} vs {best:9.2f} ms  p95 {g_p95:8.2f} vs {best_p95:9.2f} ms  x{best_p95 / g_p95:6.1f}  skipped {r['ghostdb_blocks_skipped']}")
sp = [q["speedup"] for q in res["queries"]]
res["geomean_speedup"] = round(statistics.geometric_mean(sp), 1)
res["median_speedup"] = round(statistics.median(sp), 1)
res["geomean_p95_speedup"] = round(statistics.geometric_mean([q["p95_speedup"] for q in res["queries"]]), 1)
res["runs_per_query"] = a.runs
res["ghostdb_threads"] = os.cpu_count()  # pool of cpu_count - 1 workers + the calling thread
res["compression"] = {
    "vs_csv": round(res["csv_bytes"] / res["ghostdb_bytes_on_disk"], 1),
    "vs_fixed_width_binary": round(res["rows"] * 60 / res["ghostdb_bytes_on_disk"], 1),
    "vs_postgres_table": round(res["pg_table_bytes"] / res["ghostdb_bytes_on_disk"], 1),
    "vs_postgres_with_indexes": round(res["pg_total_bytes"] / res["ghostdb_bytes_on_disk"], 1),
}
print(json.dumps({k: res[k] for k in ("rows", "geomean_speedup", "median_speedup", "compression")}, indent=1))
(ROOT / "bench" / "results.json").write_text(json.dumps(res, indent=1))
