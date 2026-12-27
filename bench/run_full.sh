#!/usr/bin/env bash
# The full 30M-row benchmark, from nothing to bench/results.json, then removes its ~12 GB of temporary files.
# Uses every core for roughly 20 minutes: run it plugged in, with nothing else going on.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=python
trap 'bench/pg.sh stop 2>/dev/null || true; rm -rf bench/positions.csv bench/pgdata bench/gdb_new bench/positions.duckdb*' EXIT
.venv/bin/python bench/make_dataset.py
bench/pg.sh start
caffeinate -is .venv/bin/python bench/compare.py --gdb bench/gdb_new --rounds "${ROUNDS:-200}"
