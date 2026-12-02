#!/usr/bin/env bash
cd "$(dirname "$0")/.."
for n in detect cameras service producer archive ollama; do
  [ -f "data/$n.pid" ] && kill "$(cat "data/$n.pid")" 2>/dev/null && echo "stopped $n"
  rm -f "data/$n.pid"
done
scripts/kafka.sh stop
