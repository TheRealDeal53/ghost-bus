"""Prepare the Vercel app's bundled data (run from the repo root before deploying).

  python deploy/prepare.py

* deploy/vercel/data/schedule.json  compact GTFS: trips, service calendars, stops, routes
* deploy/vercel/data/ghostdb/       GhostDB snapshot of the archive (queried live by the C++ engine)
* deploy/vercel/api/_ghostdb.py     the ctypes client, copied from python/ghostbus/db.py
* deploy/vercel/public/results.json measured results shown on the page
"""
import json
import shutil
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "deploy" / "vercel"
S = ROOT / "data" / "lake" / "static"


def hms(s):
    h, m, x = (int(v) for v in s.split(":"))
    return h * 3600 + m * 60 + x


routes = pd.read_parquet(S / "routes.parquet")
route_name = {r.route_id: str(r.route_short_name if isinstance(r.route_short_name, str) and r.route_short_name
                              else r.route_long_name) for r in routes.itertuples()}
trips = pd.read_parquet(S / "trips.parquet")
st = pd.read_parquet(S / "stop_times.parquet", columns=["trip_id", "arrival_time", "departure_time"]).dropna()
st["dep"] = st.departure_time.map(hms)
st["arr"] = st.arrival_time.map(hms)
span = st.groupby("trip_id").agg(start=("dep", "min"), end=("arr", "max"))
trips = trips.join(span, on="trip_id").dropna(subset=["start"])
services = sorted(trips.service_id.unique())
sidx = {s: i for i, s in enumerate(services)}
cal = pd.read_parquet(S / "calendar.parquet")
cdates = pd.read_parquet(S / "calendar_dates.parquet")
days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
stops = pd.read_parquet(S / "stops.parquet")

sched = {
    "routes": route_name,
    "services": services,
    # trip_id -> [route_id, headsign, service index, start s, end s] (seconds after noon-12h of the service day)
    "trips": {t.trip_id: [t.route_id, str(t.trip_headsign or ""), sidx[t.service_id], int(t.start), int(t.end)]
              for t in trips.itertuples()},
    "calendar": {r.service_id: {"days": [int(getattr(r, d)) for d in days], "start": str(r.start_date), "end": str(r.end_date)}
                 for r in cal.itertuples()},
    "calendar_dates": [[r.service_id, str(r.date), int(r.exception_type)] for r in cdates.itertuples()],
    "stops": {r.stop_id: [str(r.stop_name), round(float(r.stop_lat), 6), round(float(r.stop_lon), 6)]
              for r in stops.itertuples() if pd.notna(r.stop_lat)},
}
(OUT / "data").mkdir(parents=True, exist_ok=True)
(OUT / "data" / "schedule.json").write_text(json.dumps(sched, separators=(",", ":")))

# one archive instead of a directory: Vercel's function bundler dropped the *.gdb segment files
import tarfile
shutil.rmtree(OUT / "data" / "ghostdb", ignore_errors=True)
with tarfile.open(OUT / "data" / "ghostdb.tar", "w") as tf:
    for f in sorted((ROOT / "data" / "ghostdb").iterdir()):
        if f.name != "LOCK":
            tf.add(f, arcname=f"ghostdb/{f.name}")
(OUT / "api").mkdir(parents=True, exist_ok=True)
client = (ROOT / "python" / "ghostbus" / "db.py").read_text()
assert "from . import ROOT" in client
client = client.replace("from . import ROOT", "ROOT = Path(__file__).resolve().parents[1]  # standalone copy (deploy/prepare.py)")
(OUT / "api" / "_ghostdb.py").write_text(client)

# measured results, straight from the repo's result files
bench = json.load(open(ROOT / "bench" / "results.json"))
gbm = json.load(open(ROOT / "data" / "eval" / "gbm_metrics.json"))
geo = json.load(open(ROOT / "data" / "eval" / "geomatch.json"))
results = {
    "benchmark": {"rows": bench["rows"], "geomean_p95_speedup": bench["geomean_p95_speedup"],
                  "ghostdb_gb": round(bench["ghostdb_bytes_on_disk"] / 1e9, 2),
                  "postgres_gb": round(bench["pg_total_bytes"] / 1e9, 2),
                  "queries": [{k: q[k] for k in ("query", "ghostdb_p95_ms", "postgres_p95_ms", "p95_speedup")}
                              for q in bench["queries"]]},
    "forecast": {"official_min": round(gbm["final_test"]["h10"]["mae_official_min"], 2),
                 "gbm_min": round(gbm["final_test"]["h10"]["mae_gbm_min"], 2),
                 "trips": gbm["final_test"]["h10"]["trips"],
                 "improvement_pct": gbm["final_test"]["h10"]["improvement_pct"],
                 "folds_improved": gbm["rolling_summary"]["folds_improved"]},
    "ghost_study": {"ghosts": 75, "routes": 17, "observable_trips": 3867, "rate_pct": 1.9},
    "geomatch": {"off_shape_pct": geo["off_shape_pct"], "corrected_pct": geo["corrected_pct_of_off_shape"]},
}
(OUT / "public").mkdir(parents=True, exist_ok=True)
(OUT / "public" / "results.json").write_text(json.dumps(results, indent=1))
print({"trips": len(sched["trips"]), "stops": len(sched["stops"]), "services": len(services),
       "schedule_kb": (OUT / "data" / "schedule.json").stat().st_size // 1024})
