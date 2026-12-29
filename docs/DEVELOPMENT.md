# Development

## Demo in five minutes

No accounts or API keys: transit data and cameras are public, and the agent can run on a free local model.

```bash
# 1. build and test the database engine (~1 min)
cmake -S engine -B engine/build -DCMAKE_BUILD_TYPE=Release && cmake --build engine/build -j
engine/build/ghostdb_tests

# 2. start the rider service on King County Metro's live feed, then open the page
ghostbus serve --source live &
open http://127.0.0.1:8000

# 3. query live bus positions in GhostQL through the running service
curl -s -X POST localhost:8000/query -H 'content-type: application/json' \
  -d '{"sql":"SELECT route, count(*), avg(delay) FROM positions WHERE delay > 5m GROUP BY route ORDER BY avg(delay) DESC LIMIT 5"}'

# 4. see a route exactly as it was at a past moment (rebuilt from the raw archive)
ghostbus asof --route 7 --at "2026-12-01 17:30"

# 5. ask the agent (free local model; uses Claude instead if ANTHROPIC_API_KEY is set)
ollama serve & ollama pull qwen2.5:7b
ghostbus agent -v "When is the next bus at 3rd Ave & Pike St, and is it actually coming?"
```

```
  -> find_stop({"query": "3rd Ave & Pike St"})
  -> arrivals({"stop_id": "431"})
- 21 - 0.7 min - This bus is running about on time.
- C Line - 8.4 min - This bus is running about on time.
- D Line - 14.8 min - About 10 min late. This trip started late, likely because the bus ran late on its previous trip.
```

## Setup

```bash
brew install cmake kafka postgresql@15 ollama googletest   # macOS; Linux: your package manager
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"   # or just ".[vision]", ".[ml]", ".[analytics]", ...
python3.12 -m venv .venv-dbt && .venv-dbt/bin/pip install dbt-duckdb   # dbt pins an older protobuf
cmake -S engine -B engine/build -DCMAKE_BUILD_TYPE=Release && cmake --build engine/build -j
python -c "from ghostbus.gtfs_static import GTFS; GTFS.download()"   # static schedule
```

Tests:

```bash
engine/build/ghostdb_tests && (cd engine/build && ctest)    # standalone + GoogleTest suites
.venv/bin/python -m pytest -q
docker build --target engine .                              # the same on Linux
```

## Reproducing the results

```bash
ghostbus lake export                                         # raw archive → data/lake (Parquet)
(cd analytics && ../.venv-dbt/bin/dbt build --profiles-dir .)  # ghost trips, feed health + 36 tests
docker build -f docker/postgis.Dockerfile -t ghostbus-postgis docker
docker run -d -p 54330:5432 -e POSTGRES_USER=ghost -e POSTGRES_PASSWORD=ghost -e POSTGRES_DB=ghostbus ghostbus-postgis
ghostbus geomatch                                            # PostGIS map-matching
ghostbus evaluate --save data/eval/full && ghostbus gbm      # replay + XGBoost/SHAP
bench/run_full.sh                                            # vs PostgreSQL and DuckDB, about 20 min, plugged in
for d in 20261201 20261202 20261214; do python -m ghostbus.nowcast_data --day $d; done; python -m ghostbus.nowcast_train
python chaos/engine_crash.py; scripts/kafka.sh start && python chaos/ingest_crash.py            # kill -9 tests
k6 run -e BASE=http://127.0.0.1:8790 -e OUT=raw.json bench/load.js && python bench/load_report.py raw.json
python bench/before_after.py                                 # the code before each speed-up against today's, about 16 min; add site, riders or engine to run one
python bench/live_path.py                                    # new feed file → fresh answers, and ingest speed, about 1 min
python -m ghostbus.alerts_eval --rules                       # the first ghost rule against today's
python bench/rollup.py                                       # pandas vs PySpark vs DuckDB
docker build --target profile -t ghostbus-profile .
docker run --rm --privileged -v "$PWD/bench/gdb:/data/gdb:ro" -v "$PWD/data/profile:/out" ghostbus-profile
```

## Running

```bash
scripts/run_all.sh          # Kafka, archiver, producer, rider service, camera capture, detector
open http://127.0.0.1:8000  # rider page
scripts/stop_all.sh
```

Individual pieces (`ghostbus <command> --help`):

```bash
ghostbus archive | ingest produce|consume|direct | serve --source live|kafka|replay
ghostbus asof --route 7 --at "2026-12-01 17:30"
ghostbus grpc serve --db data/ghostdb   /   ghostbus grpc query "SELECT count(*) FROM positions"
ghostbus detect --follow | holding --route 7 | agent "..." | mcp
engine/build/ghostdb_shell data/ghostdb   # SQL shell (\help); one process owns a database at a time
```

### GhostQL

```sql
EXPLAIN SELECT route, count(*), avg(delay), count_distinct(vehicle)
FROM positions
WHERE ts > now() - 2h AND delay > 5m AND route IN ('100001', '102615')
GROUP BY route ORDER BY avg(delay) DESC LIMIT 10;
```

Table `positions(ts, vehicle, route, trip, lat, lon, speed, bearing, delay, stop_seq)`; `ts` in epoch
ms, `delay` in seconds (durations such as `5m` are accepted). Filters are conjunctive, with
`=, !=, <, <=, >, >=, BETWEEN, IN, NOT IN`.

## GhostQL

```sql
EXPLAIN SELECT route, count(*), avg(delay), count_distinct(vehicle)
FROM positions
WHERE ts > now() - 2h AND delay > 5m AND route IN ('100001', '102615')
GROUP BY route ORDER BY avg(delay) DESC LIMIT 10;
```

Table `positions(ts, vehicle, route, trip, lat, lon, speed, bearing, delay, stop_seq)`; `ts` in epoch
ms, `delay` in seconds (durations such as `5m` are accepted). Filters are conjunctive, with
`=, !=, <, <=, >, >=, BETWEEN, IN, NOT IN`.

## Data and privacy

* Transit data: King County Metro public GTFS and GTFS-realtime feeds (no key).
* Cameras: Seattle DOT public snapshots. Faces and licence plates are blurred in memory before an
  image is written; raw camera images are never stored.
* The agent sends only the rider's question and tool results to the model (none leave the machine
  with the local model).
