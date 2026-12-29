# Results at a glance

| Claim | Number | Evidence |
|---|---|---|
| Storage vs indexed PostgreSQL | **4.1 GB → 0.28 GB** for 30 M positions (14.8× smaller; 9.2× smaller than CSV) | `bench/results.json` |
| Query latency vs indexed PostgreSQL 15 | **62× geometric-mean p95** over 7 queries (95 % CI 57–64), identical results; 36× without the query answered from stored block sums; 6.2× vs DuckDB | `bench/results.json` |
| Arrival error vs the official feed | **1.81 → 1.56 min** MAE at a 10-min horizon, **−13.7 %** (95 % CI 12.9–14.7), on 5,025 trips of a day 12 days after training; **−16.4 %** on 4,021 trips of a second unseen day | `data/eval/nowcast_metrics.json` |
| Predicted ranges | 79.3 % of buses arrived inside the 80 % range; median width 5.3 min | `data/eval/nowcast_metrics.json` |
| Load, one process, no cache | **200 requests/s at p95 3 ms**, p99 8.5 ms, no errors; 400/s at p95 126 ms (open loop) | `bench/load.json` |
| Speed-ups, the code before against the code after | p95 under load **871 → 3.4 ms**; average delay per route over 30 M rows **47 → 0.5 ms**; the seven benchmark queries **6.0×** | `bench/before_after.json` |
| Riders at once | **5,000 simulated riders** on one server process, 750 requests/s, p95 **29 ms**, 34 failed of 149,985; the code before: 1.1 s | `bench/before_after.json` |
| Page quality, live site on a simulated mid-range phone | Lighthouse **100 in every category** on the home page (0.9 s to draw, 145 KB); 99–100 for speed and 100 for the rest on a bus's page | `bench/lighthouse.json` |
| New feed file to fresh answers | **45 ms** (p95 59 ms) for 703 buses, 1,411 trips and 40,231 stop predictions at rush hour | `bench/live_path.json` |
| False ghost warnings | **2,640 → 6** on two held-out days: precision 4 % → 77 %, while flagging 16 % of the trips without GPS instead of 81 % | `data/eval/ghost_rules.json` |
| Crash safety | 60 `kill -9` during writes: 0 of 845,130 acknowledged rows lost. 12 `kill -9` of the Kafka consumer plus a corrupt message: table identical to an undisturbed run | `chaos/results/` |
| Ghost trips (batch study) | **75 trips on 17 routes**, 1.9 % of 3,867 fully observed predicted trips | `ghostbus.duckdb: fct_daily_ghosts` |
| Map-matching | 7.2 % of positions > 20 m off route; **83 %** of those snapped by PostGIS; GeoPandas agrees within 1 m on 100 % | `data/eval/geomatch.json` |
| Learned bus holding (simulated) | **53 %** less rider wait, headway CV 0.89 → 0.20 | `data/models/holding_results.json` |
| Tests | 139,005 engine checks, clean under ASan, UBSan and TSan on every push; 36 dbt data tests; 86 pytest (five in a real browser); 9,289 search checks (all 9,109 pairs of a bus and a stop it serves put the right stop first, 2.1 ms a search); the whole Docker stack end to end on live data | `.github/workflows/ci.yml` |

## How each number was measured

Every number comes from a script in this repo; the file each one writes is listed. Hardware: Apple M4
laptop, 10 cores (Linux numbers: the same machine's Docker VM, 6 cores).

## GhostDB vs PostgreSQL 15 and DuckDB — `bench/compare.py` → `bench/results.json`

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
Like for like, the engine changes made these queries 6.0× faster: see the next section.

**Storage:** 9.3 bytes/row: 0.28 GB versus 4.13 GB for PostgreSQL with its indexes (14.8×), 10.8×
smaller than the PostgreSQL heap, 9.2× smaller than the CSV. Load: 26 s versus 29 s COPY + 50 s
indexing. DuckDB loads faster (6 s) and takes 0.70 GB, 2.5× GhostDB's size.

## Before and after — `bench/before_after.py` → `bench/before_after.json`

Two changes, each measured by running the code from just before it, taken from git, against today's.

**The engine.** A profile (next section) put 37 % of CPU time in hash aggregation. Blocks now store their columns' sums, and grouping looks up its hash
table once per run of equal keys. Both builds load the same 30 M rows, must return the same answers, then take turns: 90 runs per query, medians,
timed inside the engine, 10 threads.

| Query | Before, ms | After, ms | Faster |
|---|---|---|---|
| late positions per route, last 2 h | 0.82 | 0.18 | 4.5× |
| one route, last 24 h: avg/max delay | 0.65 | 0.06 | 11.3× |
| worst routes by avg delay, all data | 47 | 0.51 | 91.9× |
| buses >= 10 min late, last 15 min | 0.65 | 0.09 | 7.3× |
| hourly delay profile, one route, all data | 3.3 | 1.1 | 3.1× |
| distinct buses per route, last 24 h | 1.7 | 0.61 | 2.8× |
| count late positions, all data | 4.4 | 4.3 | 1.0× |
| avg speed per bus, all data | 54 | 22 | 2.4× |
| avg delay per route and hour, all data | 155 | 79 | 1.9× |

Geometric mean over the seven queries of the benchmark above (the first seven here): **6.0×**. A stored sum answers the third one; it cannot answer the last two, which
gain from grouping by runs alone. A plain scan ("count late positions") gained nothing.

**The site.** Every feed refresh used to stall every request. Both servers got the same open-loop load at the same time, 200 requests/s for 62 s, on the live
feed: p95 fell from **871 ms to 3.4 ms**, with no failed requests. The median was 1.3 ms before and 1.2 ms after, which is why a test that only looks at typical
requests would miss it. An earlier run read 905 → 2.2 ms. p99 moves between runs with the agency's download speed (3.3 s → 79 ms here). (Until Dec 26 this page said 1,634 → 3 ms,
from a 13-second run in which one stall weighed too much.)

**Riders.** 5,000 simulated riders each do what an open stop page does: every 20 seconds, ask for the summary and the buses, then for the arrivals at their stop
(`bench/riders.js`). They arrive over 30 s; response times count after that, failures from the start. One server process, no cache in front, on the laptop that also plays
the riders. The old and new code took turns, 3 rounds of 40 s; medians of the rounds:

| | p95 of one request | p95 of a whole refresh | p95 in each round | Requests/s | Failed |
|---|---|---|---|---|---|
| before | 1.1 s | 2.2 s | 2,220, 712, 1,143 ms | 750 | 2,590 of 149,985 |
| **after** | **29 ms** | **51 ms** | 41, 29, 15 ms | 750 | **34** of 149,985 |

The old code's number moves with the agency's download speed, because every request waited for the download: over all runs it was anywhere from 347 ms to 2.2 s. The new
code's runs read 5 to 41 ms. When all 5,000 arrived within 20 seconds, some first connections were refused: macOS lets only 128 wait to be accepted.

**One feed file, end to end** (`bench/live_path.py`): at rush hour a new file becomes fresh statuses for the whole network in 45 ms, and one rider's answer takes 6 ms more.
On the live server, 40 refreshes on a Saturday night took a median 107 ms and at most 158 ms, download included.

**The page.** Lighthouse 13.9.1 on the live site, phone profile (150 ms round trips, 1.6 Mbit/s, CPU slowed 4×), saved in `bench/lighthouse.json`. The home page scored 100 in every
category in all four runs. A bus's page scored 84, 87 and 100 for speed: the map was drawn before the answer, which then pushed it down (a shift of up to 0.32; over 0.1 counts as a problem).
On phones the map now waits for the answer: 99, 100 and 100, with a shift of at most 0.04. A browser test fails if it comes back.

## Where the time goes — `docker/profile.sh` (Linux, perf + bpftrace) → `data/profile/`

Measured before the Dec 26 engine changes, which it motivated. perf (on-CPU sampling) over the engine benchmark queries: 37 % in hash aggregation (`AggTable::group`
+ `update_agg`), 16 % decoding integer columns, 7 % decoding Gorilla floats, 10 % in malloc/free. An
eBPF probe on `sched_switch` measures what sampling cannot see, time spent off the CPU: workers were
blocked only **3.9 %** of the time, and 95 % of context switches were preemptions of runnable threads.
The thread pool is compute-bound, not lock- or I/O-bound, so the on-CPU profile is the whole story.

Engine modes (`bench/engine_modes.py`): 5.0–7.3× from 1 → 10 threads. NEON filter kernels are
1.8–3.5× faster than scalar in isolation but 1.1–1.3× end to end, and the LLVM fused-filter backend
gives no measurable gain — both because scans are decode- and aggregation-bound, as the profile shows.

## Live arrival model — `ghostbus.nowcast_train` → `data/eval/nowcast_metrics.json`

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

**A second unseen day.** The deployed model learned from Dec 1, 2 and 14. It was then scored on the recordings of Dec 26, a Saturday, from 1:27 PM to midnight (with gaps while the laptop
slept). Ten minutes ahead the error was 1.65 → 1.38 min, **−16.4 %** (95 % CI 15.5–17.4, 4,021 trips); over all horizons −16.4 % (15.4–17.5) on 2,477,415
predictions. Against GPS instead of the agency's times: −16.2 % and −15.9 %. Buses that came 2+ min before the time shown fell from 16.5 % to 11.3 %.

Limits: one full test day and most of a second, one agency, no snow or major events. The deployed model is also scored
live by a monitor (`scripts/monitor.py`) that shares no code with it.

## Is a "likely ghost" really a ghost? — `ghostbus.alerts_eval --rules` → `data/eval/ghost_rules.json`

The live site cannot wait for a trip to end before it warns someone, so its rule is a prediction, and it has a precision. The rule
is replayed poll by poll over the archive; a flag is right when no bus ever reported on that trip.

| | Flagged | Never had a bus | False warnings | Precision (95 % CI) | Trips without GPS it flagged |
|---|---|---|---|---|---|
| first rule, Dec 1–2 | 1,441 | 78 | 1,363 | 5 % (4–7) | 90 % |
| current rule, Dec 1–2 (used to choose it) | 27 | 21 | 6 | 78 % (59–89) | 24 % |
| first rule, Dec 14 and 26 (held out) | 2,745 | 105 | 2,640 | 4 % (3–5) | 81 % |
| **current rule, Dec 14 and 26 (held out)** | **26** | **20** | **6** | **77 %** (58–89) | 16 % |

6,252 trips were followed from start to end on the two held-out days (Dec 26 up to 9:40 pm). The first rule called a trip a ghost whenever no bus was
reporting on it 10 min after its start, so it also flagged buses that were late to start and buses that had already run and gone quiet. The current one
waits 15 min, remembers which trips had a bus today, and stays silent when the agency already expects the bus late.

The price is recall: of 129 held-out trips with no GPS at all it flagged 20, where the first rule flagged 105. That is deliberate, because a false "not coming" makes
someone miss a real bus. The others are shown as "no GPS yet", "starts late" or "canceled", or left the feed too soon. (Until Dec 26 this table gave the
first rule 421 flags and 17 %. That count came from a half-changed rule and a looser method.) And no GPS is not proof of no bus: a bus with a dead unit looks the same. The sample is small, so the live
monitor keeps counting.

## Commute alerts — `ghostbus.alerts_eval` → `data/eval/alerts_metrics.json`

3,278 imaginary commutes on Dec 14, checked every 4 min from 20 min before the bus as the real job does, with a model trained on
Dec 1–2. The outcome is known for 3,046.

| Alert | Right when | Sent | Right |
|---|---|---|---|
| late | it was 3+ min late | 544 | 89.7 % (median 8 min of warning) |
| early | it came 1+ min early | 289 | 74.0 % (median 16 min of warning) |
| no bus on GPS, not left yet, or canceled | no bus, or late as defined in the script | 16 | 15 of 16 |
| **all** | | **849** | **84.5 %** (81.9–86.7) |

They caught 69 % of buses 5+ min late, 73 % of buses 2+ min early, and 8 of the 33 trips that never had a bus. For buses that were fine, they
stayed quiet 92 % of the time.

## Accuracy for each route — `ghostbus.route_report` → `data/eval/route_metrics.json`

Same test as the arrival model, split by route. 100 routes had at least 15 buses to score: Ghost Bus was measurably better than the official
feed on 80, measurably worse on none, and 20 show no proven difference (the D Line, for one). Each route has
[a page to share](https://ghost-bus-one.vercel.app/about?route=44).

## On the live site — `scripts/monitor.py` → the `metrics` branch

A script that shares no code with the site records what riders are told, watches for 45 min, and scores arrivals, imaginary
commuters' alerts and likely ghosts. Results are on the [health page](https://ghost-bus-one.vercel.app/health). It is scheduled
for every 3 hours. GitHub started it by itself for the first time on Dec 27, 2026, and so far less often than asked: twice in 17 hours.

As of Dec 27: 5 sessions (three started by hand), 5,716 predictions, 1.62 → 1.36 min, **−15.8 %**. Each session came out between −14.7 and −16.5 %.

The first run (Dec 26, 1,230 predictions) read 1.36 min against 1.63 for the official feed, but 22 % of predictions had no known arrival. The
monitor now watches longer and, where the agency recorded no arrival, uses the moment GPS shows the bus within 60 m of the stop. Replayed
on four archived windows, 7–16 % stay unknown. In nearly all of those the bus stopped reporting on the trip before the stop. They are counted with their reason, never dropped
silently.

## Reliability — `chaos/`, `bench/load.js`, `python/tests/test_live_api.py`

What breaking it on purpose found, all fixed and now covered by a test:

* A crash between storing rows and remembering the last report per bus stored a redelivered snapshot twice. The
  consumer now asks the table itself what it holds.
* One undecodable message stopped the consumer for good, and one missing half-snapshot stopped offsets from ever
  being committed. Bad messages now go to `data/deadletter`; halves are dropped after 2 min.
* The feed sometimes sends NaN coordinates, which passed the "is it 0,0" check.
* Every feed refresh stalled all requests for 1–2 s, invisible to a closed-loop test. Over a
  minute at 200 requests/s, p95 fell from 871 ms to 3.4 ms once requests stopped waiting for the refresh (see *Before and after*).
* On x86 the LLVM backend passed an ARM-only flag, and a failed compile failed the query. It now interprets instead.
* The site showed buses waiting at their first stop as up to 28 min *early*, reading a layover as progress.

## Earlier study: replay-based model with SHAP — `ghostbus evaluate` + `ghostbus gbm` → `data/eval/`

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

## Ghost trips — `analytics/` (dbt over DuckDB) → `data/dbt/ghostbus.duckdb`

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

## Map-matching — `ghostbus geomatch` (PostGIS) → `data/eval/geomatch.json`

647,023 deduplicated positions joined to their trip's shape in PostGIS (UTM 10N). 7.2 % lie more than
20 m off the published shape; 83 % of those (within 150 m) are snapped onto it and the rest are rejected
as off-route. GeoPandas/Shapely reproduce the PostGIS distances within 1 m for 100 % of a 50,000-position
sample, and the online matcher used for live prediction agrees on position along the route within 1 %
of route length for 99.6 %.

## Roll-ups — `bench/rollup.py` → `bench/rollup.json`

Route-by-hour reliability over the 30 M rows, on the same Parquet input, results checked identical:
pandas 13.0 s, PySpark (10 cores) 5.2 s, DuckDB 0.23 s.

## Holding policy — `ghostbus holding --route 7` → `data/models/holding_results.json`

Simulator calibrated to Route 7 (70 stops, 240 s headway, 26 buses), 300 held-out episodes:

| Policy | Avg rider wait | Headway CV | Bunched headways | Hold / stop |
|---|---|---|---|---|
| no holding | 370 s | 0.89 | 31.7 % | 0 s |
| headway rule (0.8 × target) | 230 s | 0.59 | 0.00 % | 9.5 s |
| learned (ES) | 175 s | 0.20 | 0.02 % | 7.8 s |
