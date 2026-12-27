# Ghost Bus

**Is the bus the app shows actually coming?**

[![CI](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/ci.yml/badge.svg)](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/ci.yml)

**Live: [ghost-bus-one.vercel.app](https://ghost-bus-one.vercel.app)**. A full-screen live map with one search box. Type
"7 3rd and pike" and get one answer: how many minutes, the likely range, when to be at the stop, whether a bus that apps
still show is probably a ghost, and the bus itself coming toward you on the map. Tap any stop or bus for the same. Ghosts,
late buses, accuracy, and a console that runs GhostQL with the C++ engine inside the serverless function are one tap away.
[System health](https://ghost-bus-one.vercel.app/health) shows how accurate the live predictions have been.

Transit apps show arrival times from the agency's real-time feed, and some of those buses never
come ("ghost trips"). Ghost Bus archives King County Metro's live bus feed, stores every position
in its own C++ time-series database, finds the trips that were promised to riders but never ran,
learns where the official arrival estimates go wrong, and explains each delay to riders.

```
 KCM GTFS-rt (30 s) ──► archiver ──► data/raw (raw snapshots: the source of truth, replayable)
        │                                  │
        │                                  ├──► Parquet lake ──► dbt + DuckDB (ghost trips, feed health)
        │                                  │                 └─► PySpark roll-ups
        │                                  ├──► PostGIS map-matching (GeoPandas/Shapely cross-check)
        │                                  └──► replay ──► XGBoost correction of the official ETA (+ SHAP)
        └─► Kafka producer ──► kcm.vehicle_positions / kcm.trip_updates
                                   │
                                   ▼
            rider service (FastAPI) ── pipeline: dedupe, stale-feed check, delay join
               │   │                      ├──► GhostDB (C++20 columnar TSDB · C API · gRPC)
               │   │                      ├──► ghost-trip tracker
               │   │                      └──► predictor: map-matching + Kalman lateness + incidents
               │   └── explanations (missing trip / blocked lane / congestion / bunching / late start)
               ▼
   rider web page · JSON API ◄── MCP server ◄── LangGraph agent (Claude, or a free local model)

 SDOT cameras (2 min) ──► faces/plates blurred in memory ──► Faster R-CNN ──► incidents
 JAX bunching simulator ──► evolution-strategies holding policy
```

## At a glance

| Claim | Number | Evidence |
|---|---|---|
| Storage vs indexed PostgreSQL | **4.1 GB → 0.28 GB** for 30 M positions (14.8× smaller; 9.2× smaller than CSV) | `bench/results.json` |
| Query latency vs indexed PostgreSQL 15 | **62× geometric-mean p95** over 7 queries (95 % CI 57–64), identical results; 36× without the query answered from stored block sums; 6.2× vs DuckDB | `bench/results.json` |
| Arrival error vs the official feed | **1.81 → 1.56 min** MAE at a 10-min horizon, **−13.7 %** (95 % CI 12.9–14.7), on 5,025 trips of a day 12 days after training | `data/eval/nowcast_metrics.json` |
| Predicted ranges | 79.3 % of buses arrived inside the 80 % range; median width 5.3 min | `data/eval/nowcast_metrics.json` |
| Load, one process, no cache | **200 requests/s at p95 3 ms**, p99 8.5 ms, no errors; 400/s at p95 126 ms (open loop) | `bench/load.json` |
| Crash safety | 60 `kill -9` during writes: 0 of 845,130 acknowledged rows lost. 12 `kill -9` of the Kafka consumer plus a corrupt message: table identical to an undisturbed run | `chaos/results/` |
| Ghost trips | **75 trips on 17 routes**, 1.9 % of 3,867 fully observed predicted trips | `ghostbus.duckdb: fct_daily_ghosts` |
| Map-matching | 7.2 % of positions > 20 m off route; **83 %** of those snapped by PostGIS; GeoPandas agrees within 1 m on 100 % | `data/eval/geomatch.json` |
| Learned bus holding (simulated) | **53 %** less rider wait, headway CV 0.89 → 0.20 | `data/models/holding_results.json` |
| Tests | 139,103 engine checks, clean under ASan, UBSan and TSan on every push; 36 dbt data tests; 32 pytest; the whole Docker stack end to end on live data | `.github/workflows/ci.yml` |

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

## Results

Every number comes from a script in this repo; the file each one writes is listed. Hardware: Apple M4
laptop, 10 cores (Linux numbers: the same machine's Docker VM, 6 cores).

### GhostDB vs PostgreSQL 15 and DuckDB — `bench/compare.py` → `bench/results.json`

30 M rows: 540,882 real King County Metro positions (Dec 1–2, 2026) replayed with time shifts to
70 days. The same CSV is loaded into all three. PostgreSQL gets `(route, ts)` and `(ts)` B-tree indexes plus
covering indexes, `VACUUM ANALYZE`, 8 parallel workers and whichever JIT setting is faster per query. Every
query must return the same answer everywhere before anything is timed. Then 200 rounds, each running every
(query, system) pair once in a fresh random order, through each system's Python client; intervals resample whole rounds.

| Query | GhostDB p50 ms | PostgreSQL p50 | DuckDB p50 | GhostDB p95 ms | PostgreSQL p95 | DuckDB p95 | p95 vs PostgreSQL | Blocks skipped |
|---|---|---|---|---|---|---|---|---|
| late positions per route, last 2 h | 0.27 | 7.29 | 1.49 | 0.40 | 7.89 | 2.09 | 19.8× | 7228/7261 |
| one route, last 24 h: avg/max delay | 0.09 | 0.95 | 1.08 | 0.14 | 1.11 | 1.58 | 7.6× | 7259/7261 |
| worst routes by avg delay, all data | 0.60 | 923.39 | 16.65 | 0.91 | 1,307.84 | 20.54 | 1,445.1× | 0/7261 |
| buses >= 10 min late, last 15 min | 0.17 | 0.74 | 1.16 | 0.26 | 0.88 | 1.83 | 3.5× | 7259/7261 |
| hourly delay profile, one route, all data | 1.40 | 66.45 | 13.52 | 1.79 | 76.28 | 17.06 | 42.5× | 7061/7261 |
| distinct buses per route, last 24 h | 0.76 | 666.57 | 2.73 | 1.01 | 755.18 | 3.81 | 747.7× | 7146/7261 |
| count late positions, all data | 4.66 | 670.68 | 4.70 | 6.41 | 905.77 | 6.45 | 141.3× | 12/7261 |

Geometric mean over the seven queries, with 95 % intervals:

| | p50 | p95 |
|---|---|---|
| vs PostgreSQL 15 | **73×** (72–74) | **62×** (57–64) |
| vs DuckDB 2.0 | **6.4×** (6.3–6.5) | **6.2×** (5.7–6.6) |

How to read it:

* **One query is special.** "Worst routes, all data" decodes no sealed block: each one stores its columns' sums, and a block
  holds one route, so the answer comes from 7261 block headers. PostgreSQL would need a materialized view for that.
  Without this query the p95 geometric mean against PostgreSQL is **36.4×**.
* **A plain full scan is a tie with DuckDB** (the last row): both decode and filter 30 M integers at the same speed.
* **The machine was quiet enough to believe it:** GhostDB timed against itself under a second name came out at
  0.995 (0.98–1.01).

The Dec 14 version of this table said 21×. The engine changed since (block sums, grouping by runs of equal keys, time
pruning over flat arrays, results handed to Python a column at a time), and so did the method, so the two are not comparable.

**Storage:** 9.3 bytes/row: 0.28 GB versus 4.13 GB for PostgreSQL with its indexes (14.8×), 10.8×
smaller than the PostgreSQL heap, 9.2× smaller than the CSV. Load: 26 s versus 29 s COPY + 50 s
indexing. DuckDB loads faster (6 s) and takes 0.70 GB, 2.5× GhostDB's size.

### Where the time goes — `docker/profile.sh` (Linux, perf + bpftrace) → `data/profile/`

Measured before the Dec 26 engine changes, which it motivated. perf (on-CPU sampling) over the engine benchmark queries: 35 % in hash aggregation (`AggTable::group`
+ `update_agg`), 16 % decoding integer columns, 7 % decoding Gorilla floats, 10 % in malloc/free. An
eBPF probe on `sched_switch` measures what sampling cannot see, time spent off the CPU: workers were
blocked only **3.9 %** of the time, and 95 % of context switches were preemptions of runnable threads.
The thread pool is compute-bound, not lock- or I/O-bound, so the on-CPU profile is the whole story.

Engine modes (`bench/engine_modes.py`): 5.0–7.3× from 1 → 10 threads. NEON filter kernels are
1.8–3.5× faster than scalar in isolation but 1.1–1.3× end to end, and the LLVM fused-filter backend
gives no measurable gain — both because scans are decode- and aggregation-bound, as the profile shows.

### Live arrival model — `ghostbus.nowcast_train` → `data/eval/nowcast_metrics.json`

The model that serves riders. Every feature comes from **one** poll of the agency's feeds, so a stateless
serverless function computes exactly what training computed, with the same file (`nowcast.py`; a test compares them).

* **Model:** gradient-boosted trees on absolute error correct the official time, using GPS map-matched lateness,
  observed lateness at the last stops and its trend, distance and stops left, the bus ahead, and the network's
  lateness now. Two quantile models, widened per horizon by conformal calibration, give the likely range.
* **Test:** trained on Dec 1–2, tested on all of Dec 14. Intervals resample whole trips, because predictions
  within a trip are not independent. Stops due in the last 15 min of the archive are left out: a bus still on its
  way has no recorded arrival, and dropping only the late ones would flatter every estimate.
* **Truth:** scored against the time the agency recorded and, separately, against when the GPS track reached the
  stop. Both agree: −13.7 % and −13.4 %.
* **Not an artefact of a constant bias:** shifting the official time by its best constant gains 0 %.

| Minutes ahead | Official MAE | Ghost Bus MAE | Better by |
|---|---|---|---|
| 0–2 | 0.97 | 0.71 | 26.8 % (24.4–29.0) |
| 2–5 | 1.27 | 1.03 | 18.4 % (17.0–20.1) |
| 5–10 | 1.62 | 1.39 | 14.6 % (13.5–15.7) |
| 10–15 | 1.96 | 1.71 | 13.0 % (12.2–13.9) |
| 15–20 | 2.24 | 1.97 | 12.0 % (11.0–12.9) |
| 20–30 | 2.59 | 2.29 | 11.4 % (10.3–12.5) |

| Rider's view, 10 min ahead | Official | Ghost Bus |
|---|---|---|
| within 2 min | 66.7 % | 72.6 % |
| 90th-percentile error | 3.72 min | 3.20 min |
| bus comes 2+ min *before* the time shown | 15.6 % | 11.4 % |

First live score (Dec 26, 1,230 predictions the deployed site made about 10 min ahead): 1.36 min against 1.63 for the
official feed, 77.5 % inside the range; 22 % have no recorded arrival and are not counted,
partly because the laptop running the check slept for some of it. Treat it as a first reading, not a result.

Limits: one full test day so far, one agency, no snow or major events. The deployed model is retrained on all three days,
so its own score comes from the live monitor (`scripts/monitor.py`), which shares no code with the model.

### Reliability — `chaos/`, `bench/load.js`, `python/tests/test_live_api.py`

What breaking it on purpose found, all fixed and now covered by a test:

* A crash between storing rows and remembering the last report per bus stored a redelivered snapshot twice. The
  consumer now asks the table itself what it holds.
* One undecodable message stopped the consumer for good, and one missing half-snapshot stopped offsets from ever
  being committed. Bad messages now go to `data/deadletter`; halves are dropped after 2 min.
* The feed sometimes sends NaN coordinates, which passed the "is it 0,0" check.
* Every feed refresh stalled all requests for 1–2 s, invisible to a closed-loop test. Under an open-loop load of
  200/s, p95 fell from 1,634 ms to 3 ms once requests stopped waiting for the refresh.
* On x86 the LLVM backend passed an ARM-only flag, and a failed compile failed the query. It now interprets instead.
* The site showed buses waiting at their first stop as up to 28 min *early*, reading a layover as progress.

### Earlier study: replay-based model with SHAP — `ghostbus evaluate` + `ghostbus gbm` → `data/eval/`

Ground truth is when the bus's map-matched GPS trajectory actually reaches the stop. The replay covers
4.2 M predictions on 13,094 trips across three service days.

* **Kalman filter alone:** 6.3 % *worse* than the official feed (MAE 124.5 s vs 117.1 s). An earlier,
  36-minute evaluation had suggested it was better; the larger sample says otherwise.
* **XGBoost correction of the official ETA** (features: our GPS-tracked lateness, trend, speed and
  uncertainty, the official ETA, distance and horizon to the stop, time of day, camera incidents):

| Validation | Official MAE | Ghost Bus MAE | Better |
|---|---|---|---|
| rolling origin, 5 folds, 10-min horizon (Dec 1–2) | 1.91 min | 1.71 min | 5 of 5 folds |
| unseen later day (Dec 14), 10-min horizon, 583 trips | 1.73 min | 1.46 min | **15.7 %** |
| unseen later day, all horizons ≤ 30 min, 741 trips | 1.62 min | 1.35 min | 17.2 % |

Folds train only on earlier data with a 30-minute embargo, and no trip appears on both sides. SHAP on
the largest 1 % of remaining errors (> 5.7 min): the strongest driver is disagreement between our
GPS-tracked lateness and the official ETA (mean |SHAP| 84 s versus 16 s on typical predictions),
followed by distance and horizon to the stop.

### Ghost trips — `analytics/` (dbt over DuckDB) → `data/dbt/ghostbus.duckdb`

A trip counts as a ghost only if the official feed kept predicting it to riders past its start + 10 min,
no vehicle ever reported on it, its assigned bus was not still on an earlier trip, and its whole
scheduled window sits inside an unbroken stretch of fresh feed coverage (gaps-and-islands over the
poll history). Without that last rule, our own collection gaps and stale feeds would look like
missing buses.

Over 19,252 predicted trips: **75 ghosts on 17 routes**, which is 1.9 % of the 3,867 trips that could
be fully observed. Separately: 56 announced cancellations, 105 late appearances, and 6,641 trips
excluded because coverage broke. The South Lake Union Streetcar accounts for 30 of the ghosts.

Feed health: positions arrive a median 47 s (p95 66 s) after the bus reported them; 5.4 % of reports
repeat across polls and are deduplicated; feeds are marked stale after 90 s.

### Map-matching — `ghostbus geomatch` (PostGIS) → `data/eval/geomatch.json`

647,023 deduplicated positions joined to their trip's shape in PostGIS (UTM 10N). 7.2 % lie more than
20 m off the published shape; 83 % of those (within 150 m) are snapped onto it and the rest are rejected
as off-route. GeoPandas/Shapely reproduce the PostGIS distances within 1 m for 100 % of a 50,000-position
sample, and the online matcher used for live prediction agrees on position along the route within 1 %
of route length for 99.6 %.

### Roll-ups — `bench/rollup.py` → `bench/rollup.json`

Route-by-hour reliability over the 30 M rows, on the same Parquet input, results checked identical:
pandas 13.0 s, PySpark (10 cores) 5.2 s, DuckDB 0.23 s.

### Holding policy — `ghostbus holding --route 7` → `data/models/holding_results.json`

Simulator calibrated to Route 7 (70 stops, 240 s headway, 26 buses), 300 held-out episodes:

| Policy | Avg rider wait | Headway CV | Bunched headways | Hold / stop |
|---|---|---|---|---|
| no holding | 370 s | 0.89 | 31.7 % | 0 s |
| headway rule (0.8 × target) | 230 s | 0.59 | 0.00 % | 9.5 s |
| learned (ES) | 175 s | 0.20 | 0.02 % | 7.8 s |

## Live deployment (Vercel)

`deploy/vercel/` is the public web app: static pages plus a FastAPI function on Vercel's Python runtime.

* **Live endpoints** read KCM's GTFS-realtime feeds on demand, predict arrivals, and classify every trip the
  official feed is predicting: tracked, upcoming, late start (its bus is still on an earlier trip), canceled, or
  **likely ghost** (past start + 10 min, still predicted to riders, no bus reporting on it, its assigned bus not
  running anything else). The feed is cached for 20 s per instance and at the CDN, so traffic never multiplies
  requests to the agency. If the agency's feed fails, the last good data is shown and labelled stale, predictions
  stop after 3 min, and after 10 min the site says the feed is down.
* **`/api/query`** runs GhostQL (SELECT and EXPLAIN only) over an archived snapshot with `libghostdb.so`,
  built for Amazon Linux 2023 by `deploy/build_engine_linux.sh`, which runs all engine checks first.
* **`/api/health`, `/api/metrics`** (Prometheus) and the [health page](https://ghost-bus-one.vercel.app/health).

```bash
deploy/deploy.sh    # tests, deploys, checks the live site (scripts/smoke.py), rolls back if it is not healthy
```

`.github/workflows/monitor.yml` scores the live site every 3 hours: it records what riders were told about 10 min
ahead, watches when those buses arrive, and appends the result to the `metrics` branch.

Found while deploying: linking libstdc++ statically into the engine without hiding its symbols let them bind
to another C++ runtime loaded in the Python process. `istream >> uint32_t` then failed silently, so the
engine read no segment ids from MANIFEST and served only the WAL (213K of 541K rows). The build now uses
`-Wl,--exclude-libs,ALL`, and the engine refuses to open a table whose MANIFEST does not parse.

## Components

| Area | Where | What |
|---|---|---|
| Time-series DB | `engine/` | C++20 columnar store: route-partitioned 4096-row blocks sorted by (vehicle, ts); delta-of-delta timestamps, Gorilla XOR floats, adaptive FOR/RLE/delta integer codec; zone maps + bloom filters; mmap'd immutable segments; WAL + MANIFEST commit |
| Query engine | `engine/src/{parser,planner,executor}.cpp` | GhostQL (SQL subset) → constant folding, dictionary resolution, predicate normalisation → block-parallel scan on a work-stealing pool with NEON/AVX2 kernels and hash aggregation |
| LLVM backend | `engine/src/jit.cpp` | Optional: WHERE clause → LLVM IR → clang -O3 → dlopen'd fused filter kernel |
| Interfaces | `engine/include/ghostdb/ghostdb.h`, `python/ghostbus/{db,grpc_server}.py`, `proto/` | C ABI; Python client over ctypes; gRPC service with streamed row batches |
| Tests | `engine/tests/`, `analytics/tests/`, `python/tests/` | GoogleTest (codec fuzzing, crash recovery, differential queries), dbt data tests, pytest |
| Ingest | `python/ghostbus/{archive,ingest,pipeline}.py` | 30 s polling, Kafka (KRaft) with raw protobuf, at-least-once consumer with idempotent dedupe |
| Lake + warehouse | `python/ghostbus/lake.py`, `analytics/` | Archive → partitioned Parquet; dbt over DuckDB: staging, gaps-and-islands coverage, trip outcomes, ghost marts, feed health |
| Geospatial | `python/ghostbus/{geo,geomatch}.py` | Online windowed map-matcher; PostGIS spatial joins and snapping, GeoPandas/Shapely cross-check |
| Live prediction | `python/ghostbus/{nowcast,nowcast_data,nowcast_train,trees,schedpack}.py` | Single-poll features, point + conformal quantile trees, numpy-only inference, 1.5 MB packed schedule |
| Prediction (replay) | `python/ghostbus/{predict,gbm,forecast}.py` | Kalman lateness filter; XGBoost correction with rolling-origin validation and SHAP; TF/Keras residual exported to ONNX |
| Reproducibility | `python/ghostbus/asof.py` | Rebuild any route as it was at a past time from the raw archive |
| Cameras | `python/ghostbus/{cameras,detect}.py` | Haar face/plate blur before disk; torchvision Faster R-CNN; stationary-vehicle tracking |
| Agent | `python/ghostbus/{mcp_server,agent}.py` | MCP server over the rider API; LangGraph graph on Claude or a local Ollama model |
| Holding RL | `python/ghostbus/holding.py` | JAX bunching simulator (jit + vmap), evolution-strategies policy search |
| Linux / ops | `Dockerfile`, `docker-compose.yml`, `docker/`, `monitoring/` | Engine build + tests on Linux, perf/bpftrace profiling image, slim serving image; `docker compose up` runs Kafka, PostGIS, the pipeline, Prometheus with alerts and Grafana (localhost:3000) |
| Reliability | `chaos/`, `bench/load.js`, `scripts/{e2e,smoke,monitor}.py` | Crash and corruption tests, open-loop load test, end-to-end stack test, post-deploy check, live accuracy scoring |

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

## Data and privacy

* Transit data: King County Metro public GTFS and GTFS-realtime feeds (no key).
* Cameras: Seattle DOT public snapshots. Faces and licence plates are blurred in memory before an
  image is written; raw camera images are never stored.
* The agent sends only the rider's question and tool results to the model (none leave the machine
  with the local model).

## Known limitations

* **Archive coverage.** About 14 hours of feed on Dec 1–2 (with gaps while the laptop slept) plus
  Dec 14 onward. Ghost trips are reported over fully observed trips only, not as a per-day rate.
* **Benchmark scale** comes from time-shifting real traces, so ids repeat across copies; timings were
  taken on a laptop in use, not a dedicated server; the A/A check above bounds the noise.
* **Camera incidents** so far are all congestion, and none occurred on the held-out day, so the
  incident-specific accuracy claim from the earlier short evaluation has been withdrawn.
* **AVX2** kernels are compiled and tested only where x86 hardware is available; measured numbers are NEON.
* **Holding policy** runs in simulation only; rider demand is assumed.
* Not built: AWS (S3/Athena/Glue), Superset dashboard, Flink/Airflow, Kubernetes.
