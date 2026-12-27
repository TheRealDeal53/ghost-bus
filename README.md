# Ghost Bus

**Is the bus the app shows actually coming?**

[![CI](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/ci.yml/badge.svg)](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/ci.yml)

**Live for Seattle: [ghost-bus-one.vercel.app](https://ghost-bus-one.vercel.app)**

Type "7 3rd and pike" or "44 uw" and get one answer: how many minutes, the likely range, when to be at the stop, and whether a bus that other apps
still show is probably not coming. Save your usual commute, and your phone tells you when that bus is missing, late or early.

## What is in it

**1. A time-series database written from scratch (C++20).** 30 million bus positions take 0.28 GB, against 4.1 GB in indexed PostgreSQL. Seven
queries run **62× faster at p95** than PostgreSQL 15 with covering indexes (36× without the one query it answers from stored
sums) and 6.2× faster than DuckDB, with identical answers. 60 `kill -9` during writes lost 0 of 845,130 acknowledged rows.

**2. Arrival times better than the agency's own.** About 10 minutes ahead, the average error falls from **1.81 to 1.56 min (−13.7 %)** on
5,025 trips, on a day 12 days after the training data. It was measurably better on 80 of 100 routes and measurably worse on none.

**3. Ghost buses and commute alerts, with their error rates published.** On a day not used to choose the rule, 11 of 15 trips called likely ghosts never had a
bus (73 %, 95 % CI 48–89). It misses most of them on purpose, because a false "not coming" makes someone miss a bus. In a replay of 3,046 commutes, **84.5 %** of alerts were right.

**4. It runs unattended, for free, and checks itself.** Every deploy is tested, checked live, and rolled back if unhealthy. Every 3 hours an independent script
compares what riders were told with what the buses did and publishes it on the [health page](https://ghost-bus-one.vercel.app/health).

## How it works

```
 King County Metro's live feeds
   ├─► live site: features from one poll ─► trees + ranges ─► map, arrivals, ghosts
   │                                             └─► schedule + queue ─► commute alerts (web push)
   └─► archive (every 30 s) ─► GhostDB (C++) ─► training, ghost study, benchmarks
```

## Try it

```bash
cmake -S engine -B engine/build -DCMAKE_BUILD_TYPE=Release && cmake --build engine/build -j
engine/build/ghostdb_tests           # the database's own tests
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

## Read more

| | |
|---|---|
| [Results](docs/RESULTS.md) | every number, how it was measured, and the script that reproduces it |
| [Architecture](docs/ARCHITECTURE.md) | the engine, the live site, the alerts, and what each folder does |
| [Development](docs/DEVELOPMENT.md) | setup, demo, reproducing results, GhostQL, data and privacy |
| [Limitations](docs/LIMITATIONS.md) | what has not been proven yet |

The biggest gap: the accuracy above comes from one full test day. Two to four weeks of live scores are being collected now.
