# Results at a glance

| Claim | Number | Evidence |
|---|---|---|
| Storage vs indexed PostgreSQL | **4.1 GB → 0.28 GB** for 30 M positions (14.8× smaller; 9.2× smaller than CSV) | `bench/results.json` |
| Query latency vs indexed PostgreSQL 15 | **62× geometric-mean p95** over 7 queries (95 % CI 57–64), identical results; 36× without the query answered from stored block sums; 6.2× vs DuckDB | `bench/results.json` |
| Arrival error vs the official feed | **1.77 → 1.27 min** MAE at a 10-min horizon, **−28.3 %** (95 % CI 27.6–29.1), on 8,263 trips of a day the model had never seen; the model before it managed −16.3 % on the same day | `data/eval/nowcast_metrics.json` |
| Predicted ranges | 83.1 % of buses arrived inside the 80 % range; median width 5.1 min | `data/eval/nowcast_metrics.json` |
| Load, one process, no cache | **200 requests/s at p95 3 ms**, p99 8.5 ms, no errors; 400/s at p95 126 ms (open loop) | `bench/load.json` |
| Speed-ups, the code before against the code after | p95 under load **871 → 3.4 ms**; average delay per route over 30 M rows **47 → 0.5 ms**; the seven benchmark queries **6.0×** | `bench/before_after.json` |
| Riders at once | **5,000 simulated riders** on one server process, 750 requests/s, p95 **29 ms**, 34 failed of 149,985; the code before: 1.1 s | `bench/before_after.json` |
| Page quality, live site on a simulated mid-range phone | Lighthouse **100 in every category** on the home page (0.9 s to draw, 152 KB); on a bus's page 99–100 for speed in eight of nine runs, 78 in the other | `bench/lighthouse.json` |
| New feed file to fresh answers | **49 ms** (p95 63 ms) for 703 buses, 1,411 trips and 40,231 stop predictions at rush hour | `bench/live_path.json` |
| Missing buses | 88 of 102 warnings right (**86 %**), **69 %** of missing buses found, **43 % before they were due**. The rule it replaced: 79 %, 73 %, none early. Seven days, each judged by a model that never saw it | `data/eval/noshow_metrics.json` |
| Commute alerts | **89.1 %** of 2,699 alerts right in a replay of 10,043 commutes, and quiet for 94.7 % of the buses that were fine | `data/eval/alerts_metrics.json` |
| Watching the live model | a broken input noticed after a median **9 hours**, no false alarm in 300 simulated 40-day stretches; one automatic refresh then removes 9.3 % of the error | `data/eval/drift_metrics.json` |
| Crash safety | 60 `kill -9` during writes: 0 of 845,130 acknowledged rows lost. 12 `kill -9` of the Kafka consumer plus a corrupt message: table identical to an undisturbed run | `chaos/results/` |
| Ghost trips (batch study) | **75 trips on 17 routes**, 1.9 % of 3,867 fully observed predicted trips | `ghostbus.duckdb: fct_daily_ghosts` |
| Map-matching | 7.2 % of positions > 20 m off route; **83 %** of those snapped by PostGIS; GeoPandas agrees within 1 m on 100 % | `data/eval/geomatch.json` |
| Learned bus holding (simulated) | **53 %** less rider wait, headway CV 0.89 → 0.20 | `data/models/holding_results.json` |
| Tests | 139,005 engine checks, clean under ASan, UBSan and TSan on every push; 36 dbt data tests; 131 pytest (nine in a real browser); 47 checks of the wording; 9,303 search checks (all 9,109 pairs of a bus and a stop it serves put the right stop first, 2.1 ms a search); the whole Docker stack end to end on live data | `.github/workflows/ci.yml` |
| AI helper | **49 → 95 % right** on 371 questions about moments it was never tuned on, same free 7B model; replies with a made-up number 20 → 0 % | `bench/agent_eval.json` |
| AWS setup (written and tried, not switched on) | 35 resources as code. A recorder that never sleeps and a copy of the site would leave **$0.84 a month** to pay with 10,000 visits; recordings take **5.1×** less space | `bench/aws_cost.json` |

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
Measured on Dec 27. The larger models of Dec 29 add about 4 ms to each refresh of the feed and 1 ms to one rider's answer; the test with 5,000 riders has not been repeated with them.

**One feed file, end to end** (`bench/live_path.py`): at rush hour a new file becomes fresh statuses for the whole network in 49 ms, and one rider's answer takes 7 ms more (45 and 6 ms before the larger models of Dec 29).
On the live server, 40 refreshes on a Saturday night took a median 107 ms and at most 158 ms, download included.

**The page.** Lighthouse 13.9.1 on the live site, phone profile (150 ms round trips, 1.6 Mbit/s, CPU slowed 4×), measured again on Dec 30 with `bench/lighthouse.py`. The home page scored 100 in every
category in all three runs. A bus's page scored 99 or 100 for speed in eight of nine runs. In the other it scored 78, because something blocked it for a second; it did not happen again, so the cause is not known.
On Dec 27 that page still scored 84 and 87 in two of three runs: the map was drawn before the answer, which then pushed it down (a shift of up to 0.32; over 0.1 counts as a problem). On phones the map now waits for the answer, and the shift is at most 0.04. A browser test fails if it comes back.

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
  observed lateness at the last stops and its trend, distance and stops left, the bus ahead, the network's
  lateness now, and **habits**: how wrong the official time usually was on past days for this line, this stop, this hour and this stretch of road.
  A training row never sees its own day in the habits. Two quantile models, set per horizon by conformal calibration, give the likely range.
* **Test:** trained on six days (Dec 1, 2, 14, 26, 27 and 28), tested once on Dec 29. Intervals resample whole trips, because predictions
  within a trip are not independent. Stops due in the last 15 min of the archive are left out: a bus still on its
  way has no recorded arrival, and dropping only the late ones would flatter every estimate.
* **Truth:** scored against the time the agency recorded and, separately, against when the GPS track reached the
  stop. Both agree: −28.3 % and −27.1 %. Over all horizons, 4,950,894 predictions: −27.3 % (26.6–28.1).
* **Not an artefact of a constant bias:** shifting the official time by its best constant gains 1.1 %.

| Minutes ahead | Official MAE | Ghost Bus MAE | Better by |
|---|---|---|---|
| 0–2 | 0.94 | 0.57 | 39.5 % (37.4–41.6) |
| 2–5 | 1.23 | 0.80 | 35.2 % (33.9–36.7) |
| 5–10 | 1.59 | 1.11 | 30.3 % (29.4–31.3) |
| 10–15 | 1.93 | 1.41 | 26.8 % (26.2–27.5) |
| 15–20 | 2.22 | 1.66 | 25.1 % (24.3–25.8) |
| 20–30 | 2.56 | 1.95 | 23.8 % (23.0–24.7) |

| Rider's view, 10 min ahead | Official | Ghost Bus |
|---|---|---|
| within 1 min | 38.2 % | 50.6 % |
| within 2 min | 67.1 % | 81.6 % |
| 90th-percentile error | 3.58 min | 2.56 min |
| bus comes 2+ min *before* the time shown | 18.0 % | 7.3 % |

**What the habits and the extra days are worth.** The model before this one had 31 columns, no habits, and three days to learn from (Dec 1, 2 and 14). Scored on days recorded after it was
frozen, it was 16.4 % better than the official time on Dec 26, 13.4 % on Dec 27, 17.6 % on Dec 28 and 16.3 % on Dec 29.

The model on the site learned from all seven days, up to 10:46 pm on Dec 29. Days after that are its own test: `python -m ghostbus.nowcast_train --score DAY`.

Limits: one test day, one agency, all of it in December, no snow or major events. The deployed model is also scored
live by a monitor (`scripts/monitor.py`) that shares no prediction code with it.

## Will a bus come at all? — `ghostbus.noshow_train` → `data/eval/noshow_metrics.json`

Until Dec 29 a trip was called a ghost once it was 15 min overdue and no bus had reported on it that day. That is usually right and always too late. What gives a
missing bus away sooner is its *run*: one bus drives a chain of trips, and when nobody showed up for the last ones, nobody will for the next. The model averages a table
(seven situations of the run, ten moments around the start) with 100 small boosted trees, and warns when no bus is more likely than a bus.

Seven recorded days: 22,442 trips followed from start to end, 127 of them without a bus, in 60 runs. Each day is judged by a model made from the other six.

| | Warnings | Right (95 % CI) | Missing buses found | before they were due | by 5 min after |
|---|---|---|---|---|---|
| 15 min overdue | 117 | 93 = 79 % (68–88) | 73 % (60–83) | 0 % | 0 % |
| **the model** | 102 | 88 = **86 %** (76–93) | 69 % (56–79) | **43 %** | 59 % |

Missing buses come in chains, so the intervals resample whole runs. The chances it gives are honest: where it said 10, 33, 67 and 93 %, no bus came in 12, 41, 90 and 98 % of cases.

**What this does not settle.** Dec 28 and 29 were set aside as a test, but the design changed after they had been looked at (four times), so they now count as days used for choosing. At first
sight they gave 25 of 33 warnings right (76 %) with 31 % of missing buses found before they were due, against 34 of 46 (74 %) and none for the old rule. The model was frozen on Dec 29 at 11:31 pm: only days after that
are a clean test.

**No GPS is not proof of no bus.** Of 378 trips that never appeared on GPS, 245 were on lines that often run without it (the streetcars, route 547). Those lines are never judged. 8 had a bus assigned that stayed
silent, which looks like a broken GPS unit. That leaves 125 with no sign of a bus at all.

**Every rule the site has had**, replayed poll by poll through the site's own code over Dec 28 and 29 (`ghostbus.alerts_eval --rules` → `data/eval/ghost_rules.json`), with a model made from
Dec 1–27: 10,888 trips on lines that report, 40 of them without a bus.

| | Called ghosts | Right | Found | before they were due | Typical moment |
|---|---|---|---|---|---|
| no bus 10 min after the start (until Dec 26) | 5,311 | 38 = 0.7 % | 95 % | 0 % | 11 min after the start |
| 15 min overdue, never seen today (until Dec 29) | 45 | 31 = 69 % (54–81) | 78 % | 0 % | 16 min after |
| **the model** | 31 | 24 = 77 % (60–89) | 60 % | 33 % | **15 min before** |

Counting the lines that rarely report as well, the model names 24 of 168 trips without GPS.

**Riders can settle it.** A few minutes after a bus was due, the page asks the person who looked it up whether it came. Those answers do not depend on GPS. `scripts/reports.py` compares them with what the site had said;
[the status page](https://ghost-bus-one.vercel.app/health) shows the count. There are none yet.

## Commute alerts — `ghostbus.alerts_eval` → `data/eval/alerts_metrics.json`

10,715 imaginary commutes on Dec 28 and 29, checked every 4 min from 20 min before the bus as the real job does, with models made from
Dec 1–27. The outcome is known for 10,043.

| Alert | Right when | Sent | Right |
|---|---|---|---|
| late | it was 3+ min late | 1,419 | 91.3 % (median 8 min of warning) |
| early | it came 1+ min early | 1,214 | 86.3 % (median 16 min of warning) |
| not coming, not left yet, or canceled | no bus, or late as defined in the script | 66 | 63 of 66 |
| **all** | | **2,699** | **89.1 %** (87.9–90.3) |

They caught 71 % of buses 5+ min late, 81 % of buses 2+ min early, and 42 of the 166 trips that never had a bus on GPS (most of those are on lines that rarely report). For buses that were fine, they
stayed quiet 94.7 % of the time. The version before, on Dec 14: 84.5 % right, quiet 92 % of the time.

## Accuracy for each route — `ghostbus.route_report` → `data/eval/route_metrics.json`

The arrival test split by route, with a model made from Dec 1–27 (27.0 % better overall). 107 routes had at least 15 buses to score on Dec 29: Ghost Bus was measurably better than the official
feed on 104, measurably worse on none, and 3 show no proven difference. Another 23 had too few buses. Each route has
[a page to share](https://ghost-bus-one.vercel.app/about?route=44).

## On the live site — `scripts/monitor.py` → the `metrics` branch

A script that shares no prediction code with the site records what riders are told, watches for 45 min, and scores arrivals, imaginary
commuters' alerts and likely ghosts. It also notes the hour, the weekday and the weather. Results are on the [status page](https://ghost-bus-one.vercel.app/health). GitHub starts it every
3 hours, sometimes late.

The model before this one, Dec 26 to 29: 12 sessions, 16,438 predictions, 1.71 → 1.44 min, **−15.6 %** (between −10.2 and −21.8 % per session). 65 of 71 alerts were right, and 13 of 14 likely ghosts never appeared while it watched.

The first run (Dec 26, 1,230 predictions) read 1.36 min against 1.63 for the official feed, but 22 % of predictions had no known arrival. The
monitor now watches longer and, where the agency recorded no arrival, uses the moment GPS shows the bus within 60 m of the stop. Replayed
on four archived windows, 7–16 % stay unknown. In nearly all of those the bus stopped reporting on the trip before the stop. They are counted with their reason, never dropped
silently.

## Is the live model still good? — `ghostbus.drift`, `ghostbus.refresh` → `data/eval/drift_metrics.json`

A model goes stale when a feed changes or a season turns. Each live check compares its error with the agency's on the same buses, because traffic and weather move both while a broken model moves only one.
Shortfalls add up over checks (a one-sided CUSUM), so one bad check is not an alarm and a lasting loss is.

Replayed on seven days, 116 checks, each scored by a model that never saw its day, with faults put in on purpose:

| | Better than the agency by | Noticed | Median time |
|---|---|---|---|
| nothing wrong | 25 % | 0 false alarms in 300 simulated stretches of 40 days | |
| GPS inputs lost | 9 % | always | 3 checks = 9 hours |
| learned habits no longer match (new stop or route ids) | 10 % | always | 3 checks = 9 hours |
| times at passed stops lost | 24 % | no, and nothing is lost: the model copes | |
| the agency shifts all its times by a minute | 33 % | no: the model makes up for it | |

An alarm starts [a retrain on GitHub's machines](../.github/workflows/retrain.yml), and so does every Monday. It grows 60 trees on what the live model still gets wrong in the monitor's own recordings, then gives both models an exam on the three newest recordings,
which neither has seen. The new one is kept only if it is better beyond doubt (95 % interval above zero) and its ranges still hold. With a fault from Dec 28 on and the exam on Dec 29:

| | Live model's error | After one refresh | Better by | Kept? |
|---|---|---|---|---|
| nothing wrong | 1.30 min | 1.30 min | 0.0 % (−0.3 to 0.4) | no |
| GPS inputs lost | 1.48 | 1.34 | 9.3 % (8.5–10.2) | yes |
| learned habits no longer match | 1.62 | 1.53 | 5.6 % (5.0–6.1) | yes |
| the agency shifts all its times by a minute | 1.41 | 1.30 | 7.6 % (6.7–8.4) | yes |

It needs seven recordings from after the trouble began, so a repair takes about a day. The winner waits on a branch. `deploy/deploy.sh` and its tests decide whether riders get it.

## Does the AI helper get it right? — `bench/agent_eval.py` → `bench/agent_eval.json`

371 questions a rider might ask, about eight recorded moments on five days that were never used while the helper was being changed. The site runs with its clock stopped at each moment, so every question has one right answer. Code works it out from the same data riders saw; no AI judges another.

There are 18 kinds of question. Seven have no answer: a bus or a stop that does not exist, a bus that does not stop there, light rail, lost property, next week's delays, a feed that is down. There the right reply is to say so.

| | First version | Now |
|---|---|---|
| **Right** | 183 of 371 = 49.3 % (44–54) | **354 of 371 = 95.4 %** (93–97) |
| of the questions that have an answer | 125 of 267 = 46.8 % (41–53) | 251 of 267 = 94 % (90–96) |
| of those that have none: it says so | 58 of 104 = 55.8 % (46–65) | 103 of 104 = 99 % (95–100) |
| Said it could not help, though it could | 72 of 267 = 27 % (22–33) | 10 of 267 = 3.7 % (2–7) |
| Right tool, asked about the right bus and stop | 166 of 291 = 57 % (51–63) | 275 of 291 = 94.5 % (91–97) |
| Replies with a made-up time or number | 73 of 371 = 19.7 % (16–24) | **0 of 371 = 0 %** (0–1) |
| Seconds until the reply: half of them, 95 % of them | 27, 114 | 27, 61 |

In 13 of the 18 kinds, every reply was right. The rest: first bus 3 of 8; line or bus 9 of 16; not about arrivals 7 of 8; last bus 15 of 16; minutes 45 of 48. The first version did worst on first bus (0 of 8), last bus (0 of 16), not about arrivals (1 of 8), feed down (4 of 24).

In brackets: the 95 % range. Both versions ran once, on the same free 7-billion-parameter model (qwen2.5:7b) and the same kind of machine (GitHub's, 4 processors), which sets the waiting times. The tools themselves answer in about 0.05 seconds.

**What made the difference.**

* **The first version** handed the model raw data from eight tools and left it to find the stop, compare the buses and turn seconds into minutes.
* **Now** three tools do that in code and return one finished sentence. The model picks the tool and passes the sentence on.
* **Two checks** stand around the model: nothing is looked up that the rider did not say, and no number gets out that no tool returned. The second sent back 7 % of the replies.

**Fixed since the test.** The wrong replies showed what the tools could not do yet: take the bus's sign and the corner as one stop ("Kirkland Transit Center at Brickyard and Woodcrest"), look at a line in one direction only, and say whether the whole line is late. Now they can.
What the model had looked up in the test gets the right answer 341 of 347 times, up from 328, and no answer got worse (`--replay`: seconds, no model). We had read these questions by then, so this is no new score. The 95 % is for the version before.

**Is the marking fair?** The grader is code, so on two other moments, used for practice, every reply was read against its mark. Nine marks were wrong, all of them too strict, and were fixed for both versions before this test. After the test, every reply of both versions was read the same way. 24 marks were too strict and 4 too generous, 24 of these 28 on the first version's replies. They were fixed for both alike, with a test for every way it had misread. Four more questions, all "which comes first", had a wrong answer in the key and are left out for both. As first marked, it was 44.5 % → 93.3 % of 375. Every question and reply is in [`bench/agent_replies.jsonl`](../bench/agent_replies.jsonl).

**What it does not show.** The questions are made from our own patterns, so they test the facts more than the many ways people write. A refusal counts as right even when the reason it gives is wrong, which helps the first version.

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

## AWS: what it would use, and what that costs — `deploy/aws/test.py`, `deploy/aws/cost.py` → `bench/aws_usage.json`, `bench/aws_cost.json`

Nothing here has run in a real AWS account. The functions ran inside Amazon's own Lambda containers on an Arm machine, with the memory and the share of a processor Lambda would give them, on Metro's live feeds at 2 AM:

| | Memory given / used | Time |
|---|---|---|
| read the feeds and store them (120 times) | 256 / 61 MB | median 200 ms, p95 258 ms |
| pack one hour of recordings into one file | 1,024 / 96 MB | 0.9 s |
| start a new copy of the site and show the page | 1,769 MB | 1.3 s |
| answer for one stop, first time and later | | 455 ms with fetching the feeds, then 5 ms |

By day a poll carries more buses and takes longer; the bill hardly notices ([what a month would cost](DEPLOY.md#e-aws)). Storage was measured on 49 fully recorded hours of December: 1,469 MB as the recorder writes them, 288 MB packed.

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
