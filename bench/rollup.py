"""Nightly roll-up: per route x hour reliability over the 30 M-row position history.

Same roll-up three ways on the same Parquet input, results checked equal:
  pandas   single process (the script you'd write first)
  PySpark  local[*] across all cores, partitioned Parquet
  DuckDB   embedded columnar SQL (reference point)

Roll-up per (route, hour): reports, distinct buses, mean delay, share >= 5 min late.
  python bench/rollup.py [--csv bench/positions.csv]
Writes bench/rollup.json.
"""
import argparse
import json
import os
import shutil
import time
from pathlib import Path

import numpy as np
import pyarrow.csv as pv
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
ap = argparse.ArgumentParser()
ap.add_argument("--csv", default=str(ROOT / "bench" / "positions.csv"))
ap.add_argument("--parquet", default=str(ROOT / "bench" / "positions_parquet"))
ap.add_argument("--runs", type=int, default=3)
a = ap.parse_args()
res = {}

# 0) CSV -> Parquet (partitioned into ~64 files so Spark has parallelism)
t = time.time()
shutil.rmtree(a.parquet, ignore_errors=True)
tbl = pv.read_csv(a.csv, convert_options=pv.ConvertOptions(column_types={"route": "string", "vehicle": "string", "trip": "string"}))
os.makedirs(a.parquet)
step = (tbl.num_rows + 63) // 64
for i in range(0, tbl.num_rows, step):
    pq.write_table(tbl.slice(i, step), f"{a.parquet}/part-{i // step:03d}.parquet", compression="zstd")
res["rows"], res["parquet_s"] = tbl.num_rows, round(time.time() - t, 1)
res["parquet_bytes"] = sum(f.stat().st_size for f in Path(a.parquet).glob("*.parquet"))
del tbl


def best(fn):
    ts, out = [], None
    for _ in range(a.runs):
        t = time.perf_counter()
        out = fn()
        ts.append(time.perf_counter() - t)
    return min(ts), out


def norm(rows):
    return sorted((str(r[0]), int(r[1]), int(r[2]), int(r[3]), round(float(r[4]), 3), round(float(r[5]), 4)) for r in rows)


# 1) pandas
def pandas_rollup():
    import pandas as pd
    df = pd.read_parquet(a.parquet, columns=["ts_ms", "vehicle", "route", "delay"])
    df["hour"] = (df.ts_ms // 3_600_000) % 24
    df["late"] = (df.delay >= 300).astype(float)
    df.loc[df.delay.isna(), "late"] = np.nan
    g = df.groupby(["route", "hour"]).agg(n=("vehicle", "size"), buses=("vehicle", "nunique"),
                                          mean_delay=("delay", "mean"), late_share=("late", "mean")).reset_index()
    g = g.dropna(subset=["mean_delay"])
    return list(g[["route", "hour", "n", "buses", "mean_delay", "late_share"]].itertuples(index=False, name=None))


# 2) PySpark
def spark_rollup(spark):
    from pyspark.sql import functions as F
    df = spark.read.parquet(a.parquet)
    g = (df.withColumn("hour", (F.floor(F.col("ts_ms") / 3_600_000) % 24).cast("int"))
           .groupBy("route", "hour")
           .agg(F.count("*").alias("n"), F.countDistinct("vehicle").alias("buses"),
                F.avg("delay").alias("mean_delay"),
                F.avg(F.when(F.col("delay").isNull(), None).otherwise((F.col("delay") >= 300).cast("double"))).alias("late_share"))
           .where(F.col("mean_delay").isNotNull()))
    return [tuple(r) for r in g.collect()]


# 3) DuckDB
def duckdb_rollup():
    import duckdb
    return duckdb.sql(f"""
        select route, cast((ts_ms // 3600000) % 24 as int) as hour, count(*) n, count(distinct vehicle) buses,
               avg(delay) mean_delay, avg(case when delay is null then null when delay >= 300 then 1.0 else 0.0 end)
        from read_parquet('{a.parquet}/*.parquet') group by all having avg(delay) is not null""").fetchall()


res["pandas_s"], p_rows = best(pandas_rollup)
from pyspark.sql import SparkSession
spark = (SparkSession.builder.master(f"local[{os.cpu_count()}]").appName("ghostbus-rollup")
         .config("spark.driver.memory", "6g").config("spark.sql.shuffle.partitions", str(os.cpu_count() * 2))
         .config("spark.ui.enabled", "false").getOrCreate())
spark.sparkContext.setLogLevel("ERROR")
res["spark_s"], s_rows = best(lambda: spark_rollup(spark))
spark.stop()
res["duckdb_s"], d_rows = best(duckdb_rollup)
res["groups"] = len(p_rows)
res["results_match"] = norm(p_rows) == norm(s_rows) == norm(d_rows)
for k in ("pandas_s", "spark_s", "duckdb_s", "parquet_s"):
    res[k] = round(res[k], 2)
res["spark_speedup_vs_pandas"] = round(res["pandas_s"] / res["spark_s"], 1)
res["cores"] = os.cpu_count()
(ROOT / "bench" / "rollup.json").write_text(json.dumps(res, indent=1))
print(json.dumps(res, indent=1))
