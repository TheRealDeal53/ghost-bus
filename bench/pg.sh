#!/usr/bin/env bash
# A throwaway PostgreSQL 15 cluster for the benchmark. Usage: bench/pg.sh start|stop DIR
set -euo pipefail
export LC_ALL=en_US.UTF-8
BIN="${PG_BIN:-$(brew --prefix postgresql@15)/bin}"
DIR="${2:-bench/pgdata}"
case "$1" in
  start)
    if [ ! -f "$DIR/PG_VERSION" ]; then
      "$BIN/initdb" -D "$DIR" -U ghost --auth=trust >/dev/null
      cat >> "$DIR/postgresql.conf" <<CONF
port = 54329
listen_addresses = 'localhost'
unix_socket_directories = '/tmp'
shared_buffers = 4GB                 # the whole table fits, as it does in GhostDB's case
effective_cache_size = 12GB
work_mem = 256MB
maintenance_work_mem = 1GB
max_parallel_workers_per_gather = 8
max_parallel_workers = 10
max_worker_processes = 12
random_page_cost = 1.1               # SSD
max_wal_size = 2GB
wal_level = minimal
max_wal_senders = 0
CONF
    fi
    "$BIN/pg_ctl" -D "$DIR" -l "$DIR/log" -w start >/dev/null
    "$BIN/createdb" -h localhost -p 54329 -U ghost ghostbus 2>/dev/null || true ;;
  stop) "$BIN/pg_ctl" -D "$DIR" -m fast stop >/dev/null ;;
esac
