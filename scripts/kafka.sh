#!/usr/bin/env bash
# Local single-node Kafka (KRaft). Usage: scripts/kafka.sh start|stop|status
set -euo pipefail
cd "$(dirname "$0")/.."
KAFKA_BIN="${KAFKA_BIN:-$(brew --prefix kafka 2>/dev/null)/bin}"
CONF=config/kafka.properties
case "${1:-status}" in
  start)
    if [ ! -f data/kafka/meta.properties ]; then
      mkdir -p data/kafka
      "$KAFKA_BIN/kafka-storage" format --standalone -t "$("$KAFKA_BIN/kafka-storage" random-uuid)" -c "$CONF"
    fi
    nohup "$KAFKA_BIN/kafka-server-start" "$CONF" > data/kafka.log 2>&1 &
    echo $! > data/kafka.pid
    for i in $(seq 1 30); do
      if "$KAFKA_BIN/kafka-topics" --bootstrap-server localhost:9092 --list >/dev/null 2>&1; then break; fi
      sleep 1
    done
    for t in kcm.vehicle_positions kcm.trip_updates; do
      "$KAFKA_BIN/kafka-topics" --bootstrap-server localhost:9092 --create --if-not-exists --topic "$t" \
        --partitions 1 --config max.message.bytes=16777216 >/dev/null
    done
    echo "kafka up on localhost:9092"
    ;;
  stop)
    [ -f data/kafka.pid ] && kill "$(cat data/kafka.pid)" 2>/dev/null || true
    rm -f data/kafka.pid
    ;;
  status)
    "$KAFKA_BIN/kafka-topics" --bootstrap-server localhost:9092 --describe 2>/dev/null || echo "kafka not running"
    ;;
esac
