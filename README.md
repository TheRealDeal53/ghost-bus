# Ghost Bus

**Is the bus the app shows actually coming?**

Bus arrival predictions mostly extend a bus's current delay, so they react late to
crashes and blocked lanes and keep showing "ghost" trips that never come. Ghost Bus
stores King County Metro's live bus GPS in its own C++ time-series database, flags
ghost trips, detects incidents on Seattle's public traffic cameras, and gives
riders arrival predictions that explain the cause of each delay.

```
 KCM GTFS-rt (30 s) ──► archiver ──► data/raw (replayable)
        │
        └─► Kafka producer ──► kcm.vehicle_positions / kcm.trip_updates
                                   │
                                   ▼
            rider service (FastAPI) ── pipeline: dedupe, derived speed, delay join
               │   │                      ├──► GhostDB (C++20 columnar TSDB, C API)
               │   │                      ├──► ghost-trip tracker (SQLite side-store)
               │   │                      └──► Predictor: map-matching + Kalman lateness
               │   │                                     + camera incidents + ONNX residual model
               │   └── explanations (missing trip / blocked lane / congestion / bunching / late start)
               ▼
   rider web page · JSON API ◄── MCP server ◄── LangGraph agent (Claude, or free local model via Ollama)

 SDOT cameras (2 min) ──► faces/plates blurred in memory ──► Faster R-CNN ──► incidents
 JAX bunching simulator ──► evolution-strategies holding policy
```

## At a glance

| Claim | Number | Evidence |
|---|---|---|
| Columnar storage vs raw CSV | **9.8× smaller** (8.76 bytes/row) | `bench/results.json` |
| Late-bus queries vs PostgreSQL 15 | **42× faster** (geo-mean of 7 queries, identical results) | `bench/results.json` |
| Arrival error vs the official feed | **6.9 %** lower overall, **13.1 %** on trips through camera-detected congestion | `data/eval/held_out_metrics.json` |
| Learned bus holding (simulated) | **53 %** less rider wait, headway CV 0.89 → 0.20 | `data/models/holding_results.json` |
| Tests | 66k engine checks (codec fuzzing, crash recovery, differential queries), ASan clean | `engine/tests/test_main.cpp` |

## Demo in five minutes

No accounts or API keys needed: transit data and cameras are public, and the agent can run on a
free local model.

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
#    or, with the service stopped (one process owns the database), the interactive shell:
#    engine/build/ghostdb_shell data/ghostdb      then   \ir SELECT count(*) FROM positions WHERE delay > 10m

# 4. ask the agent (free local model; uses Claude instead if ANTHROPIC_API_KEY is set)
ollama serve & ollama pull qwen2.5:7b
ghostbus agent -v "When is the next bus at 3rd Ave & Pike St, and is it actually coming?"
```

The agent's `-v` output shows each step: it calls the MCP tools (`find_stop`, then `arrivals`) and
answers only from what they return.

```
  -> find_stop({"query": "3rd Ave & Pike St"})
  -> arrivals({"stop_id": "431"})
- 21 - 0.7 min - This bus is running about on time.
- C Line - 8.4 min - This bus is running about on time.
- D Line - 14.8 min - About 10 min late. This trip started late, likely because the bus ran late on its previous trip.
```

To rerun the benchmark against PostgreSQL: `python bench/make_dataset.py && python bench/compare.py`.

## Results (measured on this machine)

All numbers below come from scripts in this repo; the files they write are listed so
they can be re-run. Apple M-series laptop, 10 cores.

### GhostDB vs PostgreSQL 15 — `bench/compare.py` → `bench/results.json`

30 M rows: 133 real King County Metro snapshots (~1.1 h of every bus) replayed
with time shifts to ~21.6 days. Same CSV loaded into both. PostgreSQL: `(route, ts)` and `(ts)`
B-tree indexes, `VACUUM ANALYZE`, 8 parallel workers, best of JIT on/off. Every query's result
is checked to be identical in both engines before timing (median of 7 warm runs, Python clients).

| Query | GhostDB ms | PostgreSQL ms | Speedup | Blocks skipped |
|---|---|---|---|---|
| late positions per route, last 2 h | 0.8 | 7.22 | 9.0× | 7236/7266 |
| one route, last 24 h: avg/max delay | 0.75 | 36.64 | 49.1× | 7257/7266 |
| worst routes by avg delay, all data | 45.04 | 3002.06 | 66.6× | 0/7266 |
| buses >= 10 min late, last 15 min | 0.84 | 1.0 | 1.2× | 7263/7266 |
| hourly delay profile, one route, all data | 3.74 | 286.3 | 76.5× | 7063/7266 |
| distinct buses per route, last 24 h | 3.38 | 1906.09 | 563.8× | 6923/7266 |
| count late positions, all data | 3.86 | 613.21 | 159.0× | 413/7266 |

Geometric-mean speedup **42.3×**, median **66.6×**. The last-15-minutes query is a
tie (both sub-millisecond, index vs zone map); `COUNT(DISTINCT)` is PostgreSQL's weakest case.

**Storage:** 8.76 bytes/row on disk — **9.8×** smaller than the CSV,
6.8× smaller than fixed-width binary rows, 11.5× smaller than the PostgreSQL heap and
**15.7×** smaller than PostgreSQL with its indexes. Load: 26.3 s vs
20.4 s COPY + 51.6 s indexing.

### Engine internals — `bench/engine_modes.py` → `bench/engine_modes.json`

| Mode | full group-by | 3-filter count | geo box | one-route hourly |
|---|---|---|---|---|
| 1 thread | 221.45 | 63.85 | 91.13 | 22.77 |
| 10 threads | 43.95 | 11.01 | 13.62 | 3.12 |
| 10 threads, SIMD off | 44.21 | 13.97 | 15.43 | 3.4 |
| 10 threads, LLVM JIT | 42.37 | 12.48 | 14.13 | 3.43 |

Thread pool: 5.0–7.3× from 1→10 threads. NEON filter kernels run 1.8–3.5× faster than
scalar in isolation (`ghostdb_bench micro`) but only 1.1–1.3× end to end, because scans are decode-bound;
for the same reason the LLVM fused-filter backend gives no measurable gain on these queries.

### Arrival prediction vs the official feed — `ghostbus evaluate` → `data/eval/`

Ground truth = when the bus's map-matched GPS trajectory actually reaches the stop. Model trained
on the first 70 % of the archive, scored on the last 36.0 min only:

| Trips | Official MAE | Ghost Bus MAE | Better |
|---|---|---|---|
| all (803 trips, 174,834 predictions) | 97.5 s | 90.8 s | **6.9 %** |
| passing an active camera incident (133 trips) | 115.9 s | 100.7 s | **13.1 %** |
| disrupted (lost ≥ 2 min after prediction) | 214.1 s | 200.3 s | 6.5 % |

### Ghost trips — `data/summary.json`

In 1.1 h: **9 ghost trips on 4 routes** (6 confirmed: scheduled end passed
with no bus), separate from 7 announced cancellations and 3 trips that turned up late.

### Holding policy — `ghostbus holding --route 7` → `data/models/holding_results.json`

Simulator calibrated to Route 7 (70 stops, 240 s headway, 26 buses), 300 held-out episodes:

| Policy | Avg rider wait | Headway CV | Bunched headways | Hold / stop |
|---|---|---|---|---|
| no holding | 370 s | 0.89 | 31.7 % | 0 s |
| headway rule (0.8 × target) | 230 s | 0.59 | 0.00 % | 9.5 s |
| learned (ES) | 175 s | 0.20 | 0.02 % | 7.8 s |


## Components

| Area | Where | What |
|---|---|---|
| Time-series DB | `engine/` | C++20 columnar store: route-partitioned 4096-row blocks sorted by (vehicle, ts); delta-of-delta timestamps, Gorilla XOR floats, adaptive FOR/RLE/delta integer codec; zone maps + bloom filters for block skipping; mmap'd immutable segments; WAL + MANIFEST commit for crash safety |
| Query engine | `engine/src/{parser,planner,executor}.cpp` | GhostQL (SQL subset) → constant folding, dictionary resolution, interval/set predicate normalisation → block-parallel scan on a work-stealing thread pool with NEON/AVX2 filter kernels and hash aggregation |
| LLVM backend | `engine/src/jit.cpp` | Optional: compiles a query's WHERE clause to LLVM IR, optimises with clang -O3, dlopens a fused filter kernel |
| C API / client | `engine/include/ghostdb/ghostdb.h`, `python/ghostbus/db.py` | Stable C ABI; Python client over ctypes |
| Ingest | `python/ghostbus/{archive,ingest,pipeline}.py` | 30 s polling, Kafka (KRaft) topics with raw protobuf, at-least-once consumer with idempotent dedupe |
| Ghost trips | `python/ghostbus/ghosts.py` | Predicted-but-never-ran trips, separated from late starts and announced cancellations |
| Map-matching | `python/ghostbus/geo.py`, `predict.py` | Windowed point-to-polyline projection (handles loops/out-and-back), off-route rejection |
| Prediction | `python/ghostbus/predict.py` | Kalman filter on schedule-relative lateness and its trend, incident penalties, learned residual |
| Forecaster | `python/ghostbus/forecast.py` | TensorFlow/Keras residual model, time-split training, ONNX export, onnxruntime inference |
| Cameras | `python/ghostbus/{cameras,detect}.py` | SDOT catalog → corridor cameras; Haar face/plate blur before disk; torchvision Faster R-CNN; appearance-matched stationary tracking; learned lane/parking priors |
| Explanations | `python/ghostbus/explain.py` | Ranked causes with evidence |
| Agent | `python/ghostbus/{mcp_server,agent}.py` | MCP server over the rider API; LangGraph graph with two swappable model backends over the same MCP tools: Claude (`claude-opus-5-5`) or a free local model through Ollama (`qwen2.5:7b`) |
| Holding RL | `python/ghostbus/holding.py` | JAX bunching simulator (jit + vmap), evolution-strategies policy search, GTFS-calibrated |
| Evaluation | `python/ghostbus/evaluate.py` | Replays the archive; scores ours vs the official TripUpdates against GPS-derived ground truth |

## Setup

```bash
brew install cmake kafka postgresql@15 ollama # macOS; Linux: your package manager
ollama pull qwen2.5:7b                        # free local model for the agent (~4.7 GB)
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
cmake -S engine -B engine/build -DCMAKE_BUILD_TYPE=Release && cmake --build engine/build -j
python -c "from ghostbus.gtfs_static import GTFS; GTFS.download()"   # static schedule
```

Tests:

```bash
engine/build/ghostdb_tests                       # codecs, SIMD, crash recovery, differential query tests
.venv/bin/python -m pytest -q                    # Python side
```

Sanitizers: `cmake -S engine -B engine/build-asan -DGHOSTDB_SANITIZE=ON && cmake --build engine/build-asan --target ghostdb_tests`.

## Running

```bash
scripts/run_all.sh          # Kafka, archiver, producer, rider service, camera capture, detector
open http://127.0.0.1:8000  # rider page
scripts/stop_all.sh
```

Individual pieces (`ghostbus <command> --help` for options):

```bash
ghostbus archive                         # raw snapshots → data/raw
ghostbus ingest produce [--replay]       # feed (or archive) → Kafka
ghostbus ingest consume                  # Kafka → GhostDB (headless writer)
ghostbus serve --source live|kafka|replay
ghostbus detect --follow                 # camera incidents
ghostbus evaluate [--tune]               # prediction accuracy vs the official feed
ghostbus train-forecast                  # TF residual model → data/models/residual.onnx
ghostbus holding --route 7               # bunching simulator + learned holding policy
ghostbus agent "Why is the 7 late at Rainier & Henderson?"   # Claude if ANTHROPIC_API_KEY is set, else local
ghostbus agent --backend local -v "any ghost trips right now?" # free: Ollama on this machine
engine/build/ghostdb_shell data/ghostdb  # SQL shell (\help)
```

Only one process may open a GhostDB directory for writing (the rider service or
`ingest consume`, not both).

### GhostQL

```sql
EXPLAIN SELECT route, count(*), avg(delay), count_distinct(vehicle)
FROM positions
WHERE ts > now() - 2h AND delay > 5m AND route IN ('100001', '102615')
GROUP BY route ORDER BY avg(delay) DESC LIMIT 10;

SELECT bucket(ts, 15m) AS t, avg(delay) FROM positions WHERE route = '100001' GROUP BY t ORDER BY t;
```

Table `positions(ts, vehicle, route, trip, lat, lon, speed, bearing, delay, stop_seq)`;
`ts` in epoch ms, `delay` in seconds (durations such as `5m` are accepted), string
columns are GTFS ids. Filters are conjunctive (`AND`), with `=, !=, <, <=, >, >=,
BETWEEN, IN, NOT IN`.

## Data and privacy

* Transit data: King County Metro public GTFS and GTFS-realtime feeds (no key).
* Cameras: Seattle DOT public traffic-camera snapshots. Faces and licence plates are
  blurred in memory before an image is written; incident evidence images also blur
  detected people. Raw camera images are never stored.
* The agent sends only the rider's question and tool results to the Claude API.

## Known limitations

* **Short archive.** Prediction, ghost and incident numbers come from ~1.1 h of one weekday
  midday. Run the collectors for a few days and `scripts/remeasure.sh` to firm them up; time-of-day
  model features stay masked until the archive spans 2 days.
* **Camera incidents** so far are all `congestion`; stalled-vehicle reports need ~50 min of per-camera
  warm-up (lane and parking priors) and none had been confirmed at measurement time. `blocked_bus_lane`
  needs per-camera bus-lane polygons in `config/bus_lanes.json` (none are defined yet).
* **Benchmark scale** comes from time-shifting real traces, so route/vehicle ids repeat across copies.
* **Holding policy** runs in simulation only; rider demand is assumed (KCM does not publish boardings).
* **Agent:** the Claude backend needs `ANTHROPIC_API_KEY`. Without one the agent runs for free on a local
  Ollama model (`ollama serve`, `ollama pull qwen2.5:7b`), which is slower and less careful than Claude;
  `ghostbus agent --offline` exercises the same MCP tools with no model at all.
* Not built: the optional add-ons (Flink, Airflow, Spark/Hive, dbt, CUDA kernels, Rust client, three.js
  map, rerouting, Docker/Kubernetes).
