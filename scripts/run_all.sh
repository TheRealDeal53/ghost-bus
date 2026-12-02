#!/usr/bin/env bash
# Start the full live stack:
#   archiver  -> data/raw          (raw GTFS-rt snapshots, replayable)
#   Kafka     <- producer           (live feed every 30 s)
#   service   <- Kafka             (writes GhostDB, predictions, explanations, http://127.0.0.1:8000)
#   cameras   -> anonymised snapshots every 2 min; detector -> incidents
# Logs in data/*.log. Stop with scripts/stop_all.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
mkdir -p data
start() {  # name, command...
  local name=$1; shift
  if [ -f "data/$name.pid" ] && kill -0 "$(cat "data/$name.pid")" 2>/dev/null; then
    echo "$name already running"; return
  fi
  nohup "$@" > "data/$name.log" 2>&1 &
  echo $! > "data/$name.pid"
  echo "started $name (pid $!)"
}
[ -f engine/build/libghostdb.dylib ] || [ -f engine/build/libghostdb.so ] || {
  cmake -S engine -B engine/build -DCMAKE_BUILD_TYPE=Release && cmake --build engine/build -j; }
scripts/kafka.sh start
start archive   $PY -m ghostbus.archive --out data/raw --interval 30
start producer  $PY -m ghostbus.ingest produce
start service   $PY -m ghostbus.service --source kafka
start cameras   $PY -m ghostbus.cameras archive --max-cameras 60 --interval 120
start detect    $PY -m ghostbus.detect --follow
echo "rider page: http://127.0.0.1:8000"
