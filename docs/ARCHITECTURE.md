# Architecture

Everything in this repository. `docker compose up` starts the Kafka part; the public site is the smaller system described [below](#live-deployment-vercel).

```
 KCM GTFS-rt (30 s) ──► archiver ──► data/raw (raw snapshots: the source of truth, replayable)
        │                                  │
        │                                  ├──► single-snapshot model, tested on an unseen day ──► the live site
        │                                  ├──► Parquet lake ──► dbt + DuckDB (ghost trips, feed health)
        │                                  │                 └─► PySpark roll-ups
        │                                  ├──► PostGIS map-matching (GeoPandas/Shapely cross-check)
        │                                  └──► replay ──► GhostDB for the site's query box, and the earlier model study (XGBoost + SHAP)
        └─► Kafka producer ──► kcm.vehicle_positions / kcm.trip_updates
                                   │
                                   ▼
            rider service (FastAPI) ── pipeline: dedupe, stale-feed check, delay join
               │   │                      ├──► GhostDB (C++20 columnar TSDB · C API · gRPC)
               │   │                      ├──► ghost-trip tracker
               │   │                      └──► predictor: map-matching + Kalman lateness + incidents
               │   └── explanations (missing trip / blocked lane / congestion / bunching / late start)
               ▼
   rider web page · JSON API · three tools for AI assistants (MCP) ◄── LangGraph helper (Claude, or a free local model)

 SDOT cameras (2 min) ──► faces/plates blurred in memory ──► Faster R-CNN ──► incidents
 JAX bunching simulator ──► evolution-strategies holding policy
```

## Live deployment (Vercel)

`deploy/vercel/` is the public web app: static pages plus a FastAPI function on Vercel's Python runtime.

* **Live endpoints** read KCM's GTFS-realtime feeds on demand, predict arrivals, and classify every trip the
  official feed is predicting: tracked, upcoming, late start (its bus is still on an earlier trip), overdue, untracked (its line rarely sends GPS), canceled, or
  **likely ghost** ([the model and how often it is right](RESULTS.md)). The feed is cached for 20 s per instance and at the CDN, so traffic never multiplies
  requests to the agency. If the agency's feed fails, the last good data is shown and labelled stale, predictions
  stop after 3 min, and after 10 min the site says the feed is down.
* **`/api/query`** runs GhostQL (SELECT and EXPLAIN only) over an archived snapshot with `libghostdb.so`,
  built for Amazon Linux 2023 by `deploy/build_engine_linux.sh`, which runs all engine checks first.
* **`/api/health`, `/api/metrics`** (Prometheus) and the [health page](https://ghost-bus-one.vercel.app/health).

```bash
deploy/deploy.sh    # tests, deploys, checks the live site (scripts/smoke.py), rolls back if it is not healthy
```

### The pages

| File in `public/` | What it does |
|---|---|
| `index.html`, `app.js`, `search.js` | the rider's page: one search box, one answer |
| `verdict.js` | all the wording for "is it coming?". It never touches the page, so it is tested alone |
| `map.js` | the map, downloaded only when a page shows one |
| `commute.js`, `sw.js` | phone alerts |
| `about.html`, `health.html` | how it works and how accurate it is; what the live system is doing now |

`serve.py` puts the API and these pages on one port. Local work, the browser tests and the container all use it.

### Logs and errors

`python/ghostbus/obs.py` writes one JSON line per failure or slow request, with the request's id and the route template, never the full address. A crash also logs
its error message, which can quote a value from the request; that stays in the private log. Errors are grouped by what broke and where, and counted across serverless instances through the platform's cache. Script errors on riders' devices are reported to `/api/client-error` (at most 30 a minute are kept).
[What to watch](DEPLOY.md#what-to-watch)

### Commute alerts without a database

* A saved commute is one Vercel Schedule: a cron 35 min before the bus, Seattle time, carrying the stop, route, time and push address.
* The schedule puts a message on a queue. `worker.py`, which has no public address, checks the bus, sends a notification if something is
  wrong, and queues its own next look 4 min later. One alert of each kind per day.
* Each browser makes its own signing key and sends it along with its push address, so there is no server secret and no account. Removing the commute deletes the schedule and everything in it.
* Push addresses are accepted only for the browsers' own push services, so the worker cannot be aimed at another server.
* `scripts/push_probe.py` proves it end to end on the live site with a throwaway address: the alert arrived 2.9 s after the job woke.

### Found while deploying

Linking libstdc++ statically into the engine without hiding its symbols let them bind
to another C++ runtime loaded in the Python process. `istream >> uint32_t` then failed silently, so the
engine read no segment ids from MANIFEST and served only the WAL (213K of 541K rows). The build now uses
`-Wl,--exclude-libs,ALL`, and the engine refuses to open a table whose MANIFEST does not parse.

## AI helper: a check on both sides of the model

```
 question ──► model ──► check in ──► tools on the site ──► model ──► check out ──► reply
              (picks)   (did the rider   (match names, compare,   (words it)   (is every number
                         say that?)       write the answer)                     from a tool?)
```

* **The tools do the work.** `next_bus`, `line_status` and `timetable` take a bus and a stop the way people say them and return one finished sentence, in the page's own words. The model never sees an id, a timestamp or a long list.
* **On the way in**, a stop, bus or direction the rider never named is not looked up. Small models invent "northbound", or copy a stop out of their instructions. If the rider gave the number on the stop's sign, that number wins.
* **On the way out**, every number and time has to be in what the tools returned. If one is not, the reply goes back once, and after that the rider gets the tool's own sentence.

Any assistant can use the same tools at `/mcp`. [How often it is right](RESULTS.md#does-the-ai-helper-get-it-right--benchagent_evalpy--benchagent_evaljson).

## On AWS: written and tried, not switched on

`deploy/aws/` holds 35 resources as code (OpenTofu). The part that matters is a recorder that does not stop when a laptop is closed.

```
 every 30 s ──► poll (256 MB function) ──► S3 hot/ ──► pack, once an hour ──► S3 archive/, 5× smaller ──► cheaper storage after 30 days
 a visitor ──► CloudFront ──► the site's own container in a function ◄──► S3 state/ (what its copies share)
 alarms: recordings missing, packing fails, the site fails, spending ──► email
```

* **Silence is an alarm.** A recorder that has stopped sends no errors, so its alarm counts good recordings and goes off when they are missing.
* **Nothing is deleted on trust.** `pack` reads the finished file back and compares it with every poll before it deletes one.
* **No servers and no stored keys.** Each function has its own role, allowed to touch only its own part of the bucket.

It runs in CI against a stand-in for AWS and inside Amazon's own Lambda containers. [What was tried, what was not, and what a month would cost](DEPLOY.md#e-aws).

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
| Live prediction | `python/ghostbus/{nowcast,nowcast_data,nowcast_train,trees,schedpack}.py` | Single-poll features, what past days showed about each line, stop and stretch of road, point + conformal quantile trees, numpy-only inference, 1.5 MB packed schedule |
| Missing buses | `python/ghostbus/{noshow,noshow_train,looks}.py` | Will a bus come at all? A table and small trees over the bus's other trips today, with a shared memory of who has been seen |
| Model upkeep | `python/ghostbus/{drift,refresh}.py`, `scripts/{monitor,reports}.py` | Accuracy by line, hour, weekday and weather; an alarm when the live model slips; a retrain that has to win an exam; what riders report |
| Prediction (replay) | `python/ghostbus/{predict,gbm,forecast}.py` | Kalman lateness filter; XGBoost correction with rolling-origin validation and SHAP; TF/Keras residual exported to ONNX |
| Reproducibility | `python/ghostbus/asof.py` | Rebuild any route as it was at a past time from the raw archive |
| Cameras | `python/ghostbus/{cameras,detect}.py` | Haar face/plate blur before disk; torchvision Faster R-CNN; stationary-vehicle tracking |
| Tools for AI assistants | `python/ghostbus/{names,helper,mcp_http,mcp_server}.py` | What a rider says → which stop and which bus (the page's own search, in Python); three questions with one checked sentence each; MCP at `/mcp`, current protocol and two older ones, or as a local program |
| AI helper | `python/ghostbus/agent.py`, `bench/agent_eval.py` | LangGraph: model → check → tools → model → check. Looks up only what the rider said, and lets no number through that no tool returned. Claude, or a free local model |
| Holding RL | `python/ghostbus/holding.py` | JAX bunching simulator (jit + vmap), evolution-strategies policy search |
| AWS | `deploy/aws/` | OpenTofu: a recorder that never sleeps, a copy of the site, alarms and a budget; tried in CI, and priced from measured use (`cost.py`). Not switched on |
| Linux / ops | `Dockerfile`, `docker-compose.yml`, `docker/`, `monitoring/` | Engine build + tests on Linux, perf/bpftrace profiling image, slim serving image; `docker compose up` runs Kafka, PostGIS, the pipeline, Prometheus with alerts and Grafana (localhost:3000) |
| Reliability | `chaos/`, `bench/load.js`, `scripts/{e2e,smoke,monitor}.py` | Crash and corruption tests, open-loop load test, end-to-end stack test, post-deploy check, live accuracy scoring |
