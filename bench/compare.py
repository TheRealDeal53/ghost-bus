"""GhostDB vs PostgreSQL 15 vs DuckDB on identical data and equivalent queries.

  1. load the same CSV into all three (timed); report bytes on disk
  2. require every query to return the same answer everywhere
  3. time them in rounds. Each round runs every (query, system) pair once, in a fresh random
     order, so slow drift (heat, background work) hits every system alike
  4. bootstrap whole rounds for 95% intervals on p50, p95 and the geometric-mean speedups

Fairness: PostgreSQL gets the usual indexes and also covering indexes, parallel workers, and
its better JIT setting per query (chosen in pilot rounds that are not counted). Everything is
warm and goes through its own Python client. GhostDB is also timed twice under two names; that
A/A ratio must come out at 1, or the machine was too noisy to believe the rest.
Nothing is recorded on battery power, where the CPU clock is not stable (--anyway overrides).

  python bench/make_dataset.py && bench/pg.sh start && python bench/compare.py
"""
import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import psycopg

from ghostbus.db import GhostDB

ROOT = Path(__file__).resolve().parents[1]
ap = argparse.ArgumentParser()
ap.add_argument("--csv", default=str(ROOT / "bench" / "positions.csv"))
ap.add_argument("--gdb", default=str(ROOT / "bench" / "gdb"))
ap.add_argument("--duck", default=str(ROOT / "bench" / "positions.duckdb"))
ap.add_argument("--pg", default="host=localhost port=54329 user=ghost dbname=ghostbus")
ap.add_argument("--rounds", type=int, default=200)
ap.add_argument("--out", default=str(ROOT / "bench" / "results.json"))
ap.add_argument("--skip-load", action="store_true")
ap.add_argument("--anyway", action="store_true", help="run on battery power; the result file says so")
a = ap.parse_args()


def machine():
    sh = lambda *c: subprocess.run(c, capture_output=True, text=True).stdout.strip() if sys.platform == "darwin" else ""
    return {"cpu": sh("sysctl", "-n", "machdep.cpu.brand_string"), "cores": os.cpu_count(), "on_battery": "Battery Power" in sh("pmset", "-g", "batt"),
            "load_1m": round(os.getloadavg()[0], 2)}


res = {"machine_before": machine()}
if res["machine_before"]["on_battery"] and not a.anyway:
    sys.exit("on battery power: plug in first, timings would not be repeatable")
res["csv_bytes"] = os.path.getsize(a.csv)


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
    Path(a.duck).unlink(missing_ok=True)
    with duckdb.connect(a.duck) as k:
        t = time.time()
        k.execute(f"""CREATE TABLE positions AS SELECT * FROM read_csv('{a.csv}', header=true, columns={{'ts':'BIGINT','vehicle':'VARCHAR','route':'VARCHAR',
                      'trip':'VARCHAR','lat':'DOUBLE','lon':'DOUBLE','speed':'DOUBLE','bearing':'DOUBLE','delay':'INTEGER','stop_seq':'INTEGER'}}) ORDER BY ts""")
        k.execute("CHECKPOINT")
        res["duckdb_load_s"] = round(time.time() - t, 1)
with psycopg.connect(a.pg, autocommit=True) as c:
    res["pg_table_bytes"] = c.execute("SELECT pg_table_size('positions')").fetchone()[0]
    c.execute("DROP INDEX IF EXISTS positions_route_cover, positions_ts_cover")
    res["pg_total_bytes"] = c.execute("SELECT pg_total_relation_size('positions')").fetchone()[0]
    c.execute("CREATE INDEX positions_route_cover ON positions (route, ts) INCLUDE (delay, vehicle)")  # index-only scans for these queries
    c.execute("CREATE INDEX positions_ts_cover ON positions (ts) INCLUDE (delay, route, vehicle)")
    c.execute("VACUUM ANALYZE positions")
    res["pg_total_bytes_with_covering_indexes"] = c.execute("SELECT pg_total_relation_size('positions')").fetchone()[0]
    rows = c.execute("SELECT count(*), min(ts), max(ts) FROM positions").fetchone()
    top_route = c.execute("SELECT route FROM positions GROUP BY route ORDER BY count(*) DESC LIMIT 1").fetchone()[0]
res["rows"], tmin, tmax = rows
db = GhostDB(a.gdb)
st = db.stats()
res["ghostdb_bytes_on_disk"] = du(a.gdb)
res["duckdb_bytes_on_disk"] = os.path.getsize(a.duck)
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


# ------------------------------------------------------------------ timing
pg = {j: psycopg.connect(a.pg, autocommit=True) for j in ("on", "off")}
for j, c in pg.items():
    c.execute(f"SET jit = {j}")
duck = duckdb.connect(a.duck, read_only=True)
duck_sql = lambda q: q.replace("(ts / 3600000)", "(ts // 3600000)")
run = {"ghostdb": lambda i: db.query(Q[i][1]).rows, "ghostdb_again": lambda i: db.query(Q[i][1]).rows,
       "postgres_jit_on": lambda i: pg["on"].execute(Q[i][2]).fetchall(), "postgres_jit_off": lambda i: pg["off"].execute(Q[i][2]).fetchall(),
       "duckdb": lambda i: duck.execute(duck_sql(Q[i][2])).fetchall()}

n_rows = {}
for i, (name, gq, pq) in enumerate(Q):  # compared without ORDER BY/LIMIT, so ties cannot differ
    g = norm(db.query(strip_limit(gq)).rows)
    n_rows[i] = len(g)
    if not g == norm(pg["off"].execute(strip_limit(pq)).fetchall()) == norm(duck.execute(duck_sql(strip_limit(pq))).fetchall()):
        sys.exit(f"different answers: {name}")

rng = random.Random(20261226)


def rounds(n, systems):
    t = {(s, i): [] for s in systems for i in range(len(Q))}
    for _ in range(n):
        order = list(t)
        rng.shuffle(order)
        for s, i in order:
            if (s, i) in skip:
                continue
            t0 = time.perf_counter()
            run[s](i)
            t[s, i].append((time.perf_counter() - t0) * 1000)
    return t


skip = set()
pilot = rounds(6, run)  # also warms every cache
jit = {i: min(("on", "off"), key=lambda j: statistics.median(pilot[f"postgres_jit_{j}", i][1:])) for i in range(len(Q))}
skip = {(f"postgres_jit_{j}", i) for i in jit for j in ("on", "off") if j != jit[i]}
t = rounds(a.rounds, run)
T = {s: np.array([t[s if s != "postgres" else f"postgres_jit_{jit[i]}", i] for i in range(len(Q))]) for s in ("ghostdb", "ghostdb_again", "postgres", "duckdb")}

# ------------------------------------------------------------------ statistics
B = np.random.default_rng(1).integers(0, a.rounds, (4000, a.rounds))
boot = {(s, q): np.stack([np.percentile(x[B], q, axis=1) for x in v]) for s, v in T.items() for q in (50, 95)}  # (query, resample); same rounds for all systems
point = {(s, q): np.percentile(v, q, axis=1) for s, v in T.items() for q in (50, 95)}
ci = lambda x: [float(f"{v:.3g}") for v in np.percentile(x, [2.5, 97.5])]
geo = lambda x: np.exp(np.log(x).mean(0))
res["queries"] = []
for i, (name, gq, pq) in enumerate(Q):
    st_ = db.query(gq).stats
    r = {"query": name, "ghostql": gq, "sql": pq, "results_match": True, "result_rows": n_rows[i], "postgres_jit": jit[i],
         "postgres_plan": " / ".join(x[0].strip() for x in pg[jit[i]].execute("EXPLAIN " + pq).fetchall()[:3]),
         "ghostdb_blocks_skipped": f"{st_['blocks_skipped']}/{st_['blocks_total']}"}
    for s in ("ghostdb", "postgres", "duckdb"):
        r |= {f"{s}_ms": round(point[s, 50][i], 3), f"{s}_p95_ms": round(point[s, 95][i], 3), f"{s}_ms_ci": ci(boot[s, 50][i]), f"{s}_p95_ms_ci": ci(boot[s, 95][i])}
    r |= {"speedup": round(r["postgres_ms"] / r["ghostdb_ms"], 1), "p95_speedup": round(r["postgres_p95_ms"] / r["ghostdb_p95_ms"], 1),
          "speedup_vs_duckdb": round(r["duckdb_ms"] / r["ghostdb_ms"], 2), "p95_speedup_vs_duckdb": round(r["duckdb_p95_ms"] / r["ghostdb_p95_ms"], 2)}
    res["queries"].append(r)
    print(f"{name:42s} p50/p95 ms  ghost {r['ghostdb_ms']:8.2f} {r['ghostdb_p95_ms']:8.2f}   pg {r['postgres_ms']:8.2f} {r['postgres_p95_ms']:8.2f}   duck {r['duckdb_ms']:8.2f} {r['duckdb_p95_ms']:8.2f}   skipped {r['ghostdb_blocks_skipped']}")
for label, other in (("", "postgres"), ("_vs_duckdb", "duckdb")):
    for q, k in ((50, "geomean_speedup"), (95, "geomean_p95_speedup")):
        res[k + label] = float(f"{geo(point[other, q] / point['ghostdb', q]):.3g}")
        res[k + label + "_ci"] = ci(geo(boot[other, q] / boot["ghostdb", q]))
aa = geo(boot["ghostdb_again", 50] / boot["ghostdb", 50])
res["aa_ratio"], res["aa_ratio_ci"] = round(float(geo(point["ghostdb_again", 50] / point["ghostdb", 50])), 3), ci(aa)
res["aa_ok"] = bool(abs(res["aa_ratio"] - 1) < .05)
res["rounds"] = res["runs_per_query"] = a.rounds
res["ghostdb_threads"] = os.cpu_count()  # pool of cpu_count - 1 workers + the calling thread
res["versions"] = {"postgres": pg["on"].execute("SHOW server_version").fetchone()[0], "duckdb": duckdb.__version__}
res["machine_after"] = machine()
res["compression"] = {
    "vs_csv": round(res["csv_bytes"] / res["ghostdb_bytes_on_disk"], 1),
    "vs_fixed_width_binary": round(res["rows"] * 60 / res["ghostdb_bytes_on_disk"], 1),
    "vs_postgres_table": round(res["pg_table_bytes"] / res["ghostdb_bytes_on_disk"], 1),
    "vs_postgres_with_indexes": round(res["pg_total_bytes"] / res["ghostdb_bytes_on_disk"], 1),
    "vs_duckdb": round(res["duckdb_bytes_on_disk"] / res["ghostdb_bytes_on_disk"], 1),
}
print(json.dumps({k: v for k, v in res.items() if k.startswith(("geomean", "aa", "rows", "compression", "machine"))}, indent=1))
Path(a.out).write_text(json.dumps(res, indent=1))
if not res["aa_ok"]:
    sys.exit("A/A check failed: the same engine timed twice differs by more than 5%. Too noisy; run again on a quiet machine.")
