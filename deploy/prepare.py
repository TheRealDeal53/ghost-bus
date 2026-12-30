"""Prepare the Vercel app's bundled data (run from the repo root before deploying).

  python deploy/prepare.py

* data/schedpack.npz   the schedule (same file the model was trained with)
* data/nowcast.npz     the exported arrival model
* data/noshow.npz      how often no bus came, by situation (noshow.py)
* data/ghostdb.tar     GhostDB snapshot of the archive (queried live by the C++ engine)
* api/_*.py            shared code copied verbatim from python/ghostbus
* public/stops.json    stop names, positions and how many trips stop there, for on-device "near me" and search
* public/routes.json   each route's directions and their stops (positions in stops.json), for the bus + stop search
* public/results.json  measured results shown on the pages
"""
import json
import shutil
import sys
import tarfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from ghostbus.schedpack import Pack  # noqa: E402

OUT = ROOT / "deploy" / "vercel"
MODELS, EVAL = ROOT / "data" / "models", ROOT / "data" / "eval"
for d in ("data", "api", "public"):
    (OUT / d).mkdir(parents=True, exist_ok=True)

for f in ("schedpack.npz", "nowcast.npz", "noshow.npz"):
    shutil.copy(MODELS / f, OUT / "data" / f)
for f in ("nowcast.py", "looks.py", "noshow.py", "schedpack.py", "trees.py", "commute.py", "obs.py", "names.py", "helper.py", "mcp_http.py"):
    shutil.copy(ROOT / "python" / "ghostbus" / f, OUT / "api" / f"_{f}")
pack = Pack(MODELS / "schedpack.npz")
served, busy = np.unique(pack.pat_stop), pack.busy()
stops = [[pack.meta["stops"][i], pack.meta["stop_names"][i], round(float(pack.stop_lat[i]), 5), round(float(pack.stop_lon[i]), 5), busy[i]] for i in served]
(OUT / "public" / "stops.json").write_text(json.dumps(stops, separators=(",", ":")))
at = {int(i): k for k, i in enumerate(served)}
routes = {r: [[head, [at[i] for i in ix]] for head, ix in ds] for r, ds in pack.directions().items()}
(OUT / "public" / "routes.json").write_text(json.dumps(routes, separators=(",", ":")))

# one archive instead of a directory: Vercel's function bundler dropped the *.gdb segment files
shutil.rmtree(OUT / "data" / "ghostdb", ignore_errors=True)
if (ROOT / "data" / "ghostdb").is_dir():
    with tarfile.open(OUT / "data" / "ghostdb.tar", "w") as tf:
        for f in sorted((ROOT / "data" / "ghostdb").iterdir()):
            if f.name != "LOCK":
                tf.add(f, arcname=f"ghostdb/{f.name}")
elif not (OUT / "data" / "ghostdb.tar").exists():
    print("no archive snapshot here (data/ghostdb): fine for tests, not for a deployment")
(OUT / "api").mkdir(parents=True, exist_ok=True)
client = (ROOT / "python" / "ghostbus" / "db.py").read_text()
assert "from . import ROOT" in client
client = client.replace("from . import ROOT", "ROOT = Path(__file__).resolve().parents[1]  # standalone copy (deploy/prepare.py)")
(OUT / "api" / "_ghostdb.py").write_text(client)

# measured results, straight from the repo's result files
bench = json.load(open(ROOT / "bench" / "results.json"))
geo = json.load(open(EVAL / "geomatch.json"))
now = json.load(open(EVAL / "nowcast_metrics.json"))
riders = json.load(open(ROOT / "bench" / "before_after.json"))["riders"]
noshow = json.load(open(EVAL / "noshow_metrics.json"))
agent = json.load(open(ROOT / "bench" / "agent_eval.json")).get("test")  # only the moments the helper was never tuned on
alerts, byroute = json.load(open(EVAL / "alerts_metrics.json")), json.load(open(EVAL / "route_metrics.json"))
results = {
    "benchmark": {"rows": bench["rows"], "geomean_p95_speedup": bench["geomean_p95_speedup"],
                  "geomean_ci": bench.get("geomean_p95_speedup_ci"), "geomean_p50_speedup": bench.get("geomean_speedup"), "geomean_p95_vs_duckdb": bench.get("geomean_p95_speedup_vs_duckdb"),
                  "geomean_p95_without_block_sums": round(float(np.exp(np.mean([np.log(q["postgres_p95_ms"] / q["ghostdb_p95_ms"]) for q in bench["queries"] if not q["query"].startswith("worst routes")]))), 1),
                  "ghostdb_gb": round(bench["ghostdb_bytes_on_disk"] / 1e9, 2),
                  "postgres_gb": round(bench["pg_total_bytes"] / 1e9, 2),
                  "bytes_per_row": round(sum(bench["ghostdb_column_bytes_per_row"].values()), 1), "runs": bench["runs_per_query"],
                  "queries": [{k: q.get(k) for k in ("query", "ghostdb_ms", "postgres_ms", "duckdb_ms", "ghostdb_p95_ms", "postgres_p95_ms", "duckdb_p95_ms",
                                                     "p95_speedup", "ghostdb_blocks_skipped")} for q in bench["queries"]]},
    "forecast": {"test_day": now["test_day"], "at_10_min": now["test"]["agency_truth"]["10min"],
                 "rider_view": now["test"]["rider_view_10min"], "range_coverage_pct": now["test"]["range_80"]["coverage_pct"],
                 "by_horizon": [{k: h[k] for k in ("from", "to", "official_mae_min", "ours_mae_min")} for h in now["test"]["by_horizon"]],
                 "prospective": {d: r["agency_truth"]["10min"] for d, r in now.get("prospective", {}).items() if r["model"]["exported"] == now["production_model"]["exported"]}},  # later days, scored by the model that is live now
    "ghost_study": {"ghosts": 75, "routes": 17, "observable_trips": 3867, "rate_pct": 1.9},
    "ghost_check": {"days": len(noshow["model"]["trained_on"]), "trips": noshow["held_out_days"]["model"]["trips"], "missing": noshow["held_out_days"]["model"]["no_shows"],
                    **{k: noshow["held_out_days"]["model"][v] for k, v in (("right", "right"), ("caught", "caught"), ("before_due", "caught_before_due"), ("within_5_min", "caught_within_5_min"))},
                    "old_rule": {k: noshow["held_out_days"]["overdue_rule"][v] for k, v in (("right", "right"), ("caught", "caught"), ("before_due", "caught_before_due"))},
                    "prospective": noshow.get("prospective", {})},
    "alerts": {k: alerts["alerts"][k] for k in ("commutes", "outcome_known", "sent", "right", "by_kind", "caught", "quiet_when_fine")},
    "routes": {k: byroute[k] for k in ("test_day", "min_trips", "routes_listed", "routes_with_too_few_trips", "better", "worse", "routes")},
    "chaos": {k: json.load(open(ROOT / "chaos" / "results" / f"{k}_crash.json")) for k in ("engine", "ingest")},
    "load": json.load(open(ROOT / "bench" / "load.json")) if (ROOT / "bench" / "load.json").exists() else None,
    "riders": {"riders": riders["riders"], "requests_per_s": riders["after"]["requests_per_s"], "p95_ms": riders["after"]["each_request"]["p95_ms"],
               "requests": riders["after"]["requests_in_all"], "failed": riders["after"]["failed_in_all"]},
    "assistant": agent and {v: {"n": agent[v]["all"]["n"], "pct": agent[v]["all"]["pct"], "made_up": agent[v]["replies_with_a_made_up_number"]["right"]} for v in ("before", "after")},
    "geomatch": {"off_shape_pct": geo["off_shape_pct"], "corrected_pct": geo["corrected_pct_of_off_shape"]},
}
(OUT / "public" / "results.json").write_text(json.dumps(results, indent=1))
print({"stops": len(stops), "kb": {p.name: p.stat().st_size // 1024 for p in (OUT / "data").iterdir() if p.is_file()}})
