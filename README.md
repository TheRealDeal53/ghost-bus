# Ghost Bus

**Is your bus actually coming?**

[![CI](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/ci.yml/badge.svg)](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/ci.yml)
[![Uptime](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/watch.yml/badge.svg)](https://github.com/TheRealDeal53/ghost-bus/actions/workflows/watch.yml)

**Use it now, for Seattle and King County: [ghost-bus-one.vercel.app](https://ghost-bus-one.vercel.app)**

[![Typing a bus and a stop, and getting one answer](docs/demo.gif)](docs/demo.mp4)

*Recorded from the live site on 26 December 2026, including a real ghost bus. [As a video](docs/demo.mp4), 35 seconds.*

Transit apps keep counting down to buses that never show up. Type "7 3rd and pike" and Ghost Bus gives one answer, checked against live GPS: yes, no, or
take the next one instead, and when to be at the stop. It often knows a bus is missing before it is due, and can warn your phone before you leave.

| | |
|---|---|
| **28.3% less error** | than the agency's own arrival times, 10 minutes ahead (1.77 → 1.27 min, 8,263 trips on a day the model never saw) |
| **43% of missing buses** | found before they were even due, and 69% in all; 86% of the warnings were right (22,442 trips on seven days, each judged by a model that never saw it). The rule before found none early |
| **5,000 riders at once** | simulated, on one server process: 95% of requests answered within 29 ms, down from 1.1 s |
| **62× faster** | than indexed PostgreSQL at p95, on a time-series database written from scratch in C++20 (6.2× faster than DuckDB) |
| **0 of 845,130 rows lost** | after killing the database 60 times while it was writing |
| **89.1% of alerts right** | in a replay of 10,043 commutes, and quiet for 94.7% of the buses that were fine |
| **9 hours to notice** | that the live model has gone bad, with no false alarm in 300 simulated 40-day stretches. It then retrains itself, and keeps the new model only if it wins an exam |
| **49% → 95% right** | for the AI helper on 371 questions about moments it had never seen, with the same free model. It made up a number in 20% of its replies; now in none |
| **$0.84 a month** | for a recorder that never sleeps and a copy of the site on AWS, estimated from measured use at 10,000 visits. Written as code and tried in Amazon's own containers, not switched on |

[How each number was measured](docs/RESULTS.md) · [What is not proven yet](docs/LIMITATIONS.md)

## How it fits together

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 24, "rankSpacing": 36, "padding": 12, "wrappingWidth": 300}}}%%
flowchart TD
    feed(["King County Metro<br/>live GPS + arrival feeds"])

    feed --> raw["<b>Archive</b><br/>a raw copy every 30 s"]
    feed --> match["<b>Live</b><br/>match buses to trips"]

    raw --> db[("GhostDB<br/>C++20 column store")]
    raw --> train["Train, then test<br/>on an unseen day"]
    match --> model["Predict arrival<br/>and a range"]
    match --> ghost["Will a bus come at all?<br/>its earlier trips tell"]
    train -. "model" .-> model

    db -. "query box" .-> site["<b>Website</b>"]
    model --> site
    ghost --> site

    site --> push["Phone alerts<br/>(schedule + queue)"]
    site --> mcp["Tools for<br/>AI assistants (MCP)"]
    site --> obs["Logs, grouped errors,<br/>uptime check"]
    site --> score["Independent score of<br/>what riders were told"]
    score -. "retrain if it slips" .-> train
```

[Every component, and which folder it is in](docs/ARCHITECTURE.md)

## How we got to 62×

The first version, with step 1 only, measured 21× (with a looser method, so the two numbers are not strictly comparable; like for like, the steps below made these queries [6× faster](docs/RESULTS.md#before-and-after--benchbefore_afterpy--benchbefore_afterjson)). A profiler picked what to do
next: 37% of the time was in hash aggregation and 16% in decoding integers.

1. **Read less.** Rows are stored in blocks of 4,096, one route per block, sorted by bus and time. Each block keeps the smallest and largest value of every column, so
   "late buses in the last 2 hours" skips 7,228 of 7,261 blocks without opening them.
2. **Answer from the label.** Blocks also store their sums. "Average delay per route" over 30 million rows never opens a block: 0.9 ms instead of 1.3 s.
3. **Group runs, not rows.** The rows of one bus sit together, so the hash table is touched once per run of equal keys.
4. **Decide quickly what to skip.** Time bounds live in flat arrays, so testing 7,261 blocks touches a few cache lines per hundred.
5. **Don't lose it at the end.** Results are handed to Python a column at a time, not a value at a time.

**What it does not mean.** 62× is the geometric mean of the p95 of seven transit queries on a laptop (95% interval 57–64), against PostgreSQL 15 with covering indexes. Step 2 carries one
query to 1,445×; without that query the mean is **36×**. A plain full scan only ties DuckDB.

**What did not help.** Compiling filters with LLVM gained nothing. Hand-written NEON was 1.8–3.5× faster alone and 1.1–1.3× in a real query. Both are kept behind the
same tests, and neither is why it is fast.

## Decisions

| We chose | Instead of | Why | What it costs |
|---|---|---|---|
| Our own column store | PostgreSQL, DuckDB | Knowing the shape of the data (one route per block, sorted by bus) is what lets most blocks be skipped. It also fits inside the website's own process | We own the bugs: hence `kill -9` tests, three sanitizers, and 1,800 queries compared with a brute-force answer |
| Features from **one** feed snapshot | A server that tracks every bus | Any copy of the site can answer the first request it gets. The feed itself still carries each bus's last few stops | A little accuracy, and no memory of a bus that went silent, except a small shared list |
| Trees run with numpy | XGBoost on the server | XGBoost needs SciPy too: a 42 MB download even without its GPU parts. The exported model is 2.3 MB and needs only numpy, and a test holds the two equal | Slower in bulk: 1,814 arrivals at once take 44 ms. One bus's next 12 stops take 0.3 ms |
| One request refreshes the feed, the rest get the last copy | Everyone waiting for it | p95 at 200 requests/s fell from 871 ms to 3 ms | A rider can see data a few seconds older |
| Correct the agency's estimate | Predict from scratch | It is already within 1.8 minutes on average, 10 minutes ahead. The model only has to learn where it is usually wrong | We go down when their feed does, and say so |
| Warn only when a missing bus is more likely than not | Flagging everything suspicious | A false "not coming" makes someone miss a real bus, which is worse than waiting | 3 in 10 missing buses go unannounced, and lines that rarely send GPS are never judged |
| A new model has to win an exam | Retraining on a timer | New data can make a model worse. It is replaced only if the new one is better beyond doubt on recordings neither has seen | A small real gain may be left on the table |
| Tools that answer in one checked sentence | Handing an AI model the raw data | A small free model misreads lists, times and look-alike stops. Now code finds the stop, compares the buses and words the answer; the model only picks the tool. What it looks up and what it says are both checked | It can only answer what a tool covers, and says so otherwise |
| Schedule + queue for alerts | A database of users | No accounts, names or emails. A saved commute is a stop, a route, a time and the browser's push address, and turning alerts off deletes it | Tied to Vercel, and may start up to 15 minutes late, so it starts early |
| Plain JavaScript | A framework | The first page needs no build step and no map until one is shown | More care needed by hand: hence tests in a real browser |

## Run it

```bash
docker build -f deploy/Dockerfile -t ghost-bus . && docker run -p 8000:8000 ghost-bus    # the whole site, no keys needed
```

A small server with HTTPS is [one command more](docs/DEPLOY.md). To work on it:

```bash
cmake -S engine -B engine/build -DCMAKE_BUILD_TYPE=Release && cmake --build engine/build -j && engine/build/ghostdb_tests
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/python deploy/prepare.py && .venv/bin/python -m pytest -q
```

## What keeps it honest

Every push runs all of this:

* **Database:** 139,005 checks, three times: plain, with memory and undefined-behaviour checking, and with race detection. Some set a limit on how many blocks a query may read, so
  losing an optimisation fails the build even on a slow machine.
* **Predictions:** each stage against a made-up agency whose true answer is known, and the shipped model against real trips it never saw. If it stops beating the official time, the build fails.
* **Monitoring:** a model that slips must be noticed, one bad check must not raise an alarm, and a retrain that is no better must be thrown away.
* **AI helper:** a stop, a bus or a number that nobody gave it must be caught, on the way in and on the way out. Before a change ships, a real model also answers hundreds of questions with known answers.
* **Website:** the real pages in a real browser, including a ghost bus, a dead feed and a 320-pixel phone.
* **Everything together:** the one-container site, and the full Kafka stack on live data.

[Results](docs/RESULTS.md) · [Architecture](docs/ARCHITECTURE.md) · [Deploy](docs/DEPLOY.md) · [Development](docs/DEVELOPMENT.md) · [Limitations](docs/LIMITATIONS.md)
