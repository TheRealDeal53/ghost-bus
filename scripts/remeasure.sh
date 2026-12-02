#!/usr/bin/env bash
# Regenerate every reported number from the data accumulated so far.
#   1. rebuild GhostDB + ghost tracking from the raw archive (deterministic replay)
#   2. camera incidents from the anonymised snapshots
#   3. Kalman tuning on a time split, residual-model training, final evaluation
#   4. GhostDB vs PostgreSQL + engine modes (needs the Postgres cluster: see README)
# Outputs: data/eval/*.json, data/models/*.json, bench/*.json, data/summary.json
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
DB=${DB:-data/ghostdb_eval}
rm -rf "$DB"; rm -f data/ghostbus.sqlite data/ghostbus.sqlite-wal data/ghostbus.sqlite-shm
$PY -m ghostbus.ingest direct --replay --db "$DB"
$PY -m ghostbus.detect --reset
$PY -m ghostbus.evaluate --tune
$PY -m ghostbus.evaluate                                     # samples for training (no model)
$PY -m ghostbus.forecast
$PY -m ghostbus.evaluate --model data/models/residual.onnx --save data/eval/final
$PY - <<'PY'
import json, time
from ghostbus.ghosts import GhostTracker
from ghostbus.store import Store
from ghostbus.realtime import archive_snapshots
s = Store(); ts = archive_snapshots()
hours = (ts[-1] - ts[0]) / 3600 if ts else 0
summ = GhostTracker(None, s).summary()
inc = s.q("SELECT kind, count(*) AS n FROM incidents GROUP BY kind")
out = {"archive_hours": round(hours, 2), "snapshots": len(ts), "ghosts": summ,
       "ghosts_per_day_extrapolated": round(summ["ghosts"] * 24 / hours, 1) if hours else None,
       "incidents": inc, "generated": time.strftime("%Y-%m-%d %H:%M")}
open("data/summary.json", "w").write(json.dumps(out, indent=1)); print(json.dumps(out, indent=1))
PY
if [ "${SKIP_BENCH:-0}" != "1" ]; then
  $PY bench/make_dataset.py --db "$DB"
  $PY bench/compare.py
  $PY bench/engine_modes.py
fi
