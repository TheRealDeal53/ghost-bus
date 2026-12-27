"""How long from a new feed file to a rider's answer? Replays an hour of rush-hour recordings through the live site's own code.

update   parse both files, match every bus to its trip and the timetable, and label every trip (deploy/vercel/api/index.py, unchanged)
network  corrected arrival times and ranges for every stop still ahead of every bus
answer   one rider's request: one bus at one stop, the busiest stop downtown
ingest   the same files through the pipeline that fills GhostDB: parse, pair, enrich, drop repeats, append

Download time is not included (the status page shows it). One process, one core.

  python bench/live_path.py ["2026-12-14 16:30" "2026-12-14 17:30"]     -> bench/live_path.json
"""
import datetime as dt
import json
import sys
import tempfile
import time
import types
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "deploy/vercel/api")]
import index as api  # noqa: E402
from ghostbus import TZ  # noqa: E402
from ghostbus.db import GhostDB  # noqa: E402
from ghostbus.gtfs_static import GTFS  # noqa: E402
from ghostbus.pipeline import Pipeline  # noqa: E402
from ghostbus.realtime import iter_archive  # noqa: E402
from ghostbus.store import Store  # noqa: E402

at = lambda s: int(dt.datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(TZ)).timestamp())
window = sys.argv[1:3] if len(sys.argv) > 2 else ["2026-12-14 16:30", "2026-12-14 17:30"]
snaps = list(iter_archive(start=at(window[0]), end=at(window[1])))


def spread(ms):
    ms = sorted(ms)
    return {"p50": round(ms[len(ms) // 2], 1), "p95": round(ms[int(len(ms) * .95)], 1), "max": round(ms[-1], 1)}


def timed(f):
    t = time.perf_counter()
    r = f()
    return (time.perf_counter() - t) * 1000, r


update, network, answer, size, n_pred = [], [], [], [], []
for i, (t, vp, tu) in enumerate(snaps):
    api._fetch = lambda url, vp=vp, tu=tu: vp if url == api.VP_URL else tu
    api.time = types.SimpleNamespace(time=lambda t=t: t, perf_counter=time.perf_counter, sleep=lambda s: None)
    api._feed = {"at": 0.0}
    s = api._refresh()
    api._feed = s
    a, r = timed(lambda: api.arrivals(stop_id="575", horizon_min=60, route="7"))
    if i == 0:
        continue  # the first pass also fills caches
    update.append(s["process_ms"]), answer.append(a)
    if i % 3 == 0:  # the slow one: a third of the hour is plenty
        b, p = timed(lambda: sum(len(api.predicted(s, x)) for x in s["trips"]))
        network.append(b), n_pred.append(p)
    size.append((len({v["trip"] for v in s["vehicles"].values() if v["trip"]}), len(s["trips"]), sum(len(x["stops"]) for x in s["trips"])))

with tempfile.TemporaryDirectory() as d:
    db = GhostDB(d + "/db")
    pipe = Pipeline(db, GTFS(), Store(d + "/store.sqlite"))
    pipe.on_snapshot(*snaps[0][1:])
    before, ingest = pipe.rows_written, [timed(lambda: pipe.on_snapshot(vp, tu))[0] for _, vp, tu in snaps[1:]]
    rows = pipe.rows_written - before
    db.close()

busiest = max(size)
r = {"window": window, "snapshots": len(update), "busiest": dict(zip(("buses", "trips", "stop_predictions_in_feed"), busiest)),
     "update_ms": spread(update), "answer_ms": spread(answer), "network_ms": spread(network), "network_predictions_p50": sorted(n_pred)[len(n_pred) // 2],
     "ingest": {"rows": rows, "seconds": round(sum(ingest) / 1000, 2), "rows_per_s": round(rows / (sum(ingest) / 1000)), "snapshot_ms": spread(ingest),
                "times_real_time": round((snaps[-1][0] - snaps[0][0]) / (sum(ingest) / 1000))}}
Path(ROOT / "bench/live_path.json").write_text(json.dumps(r, indent=1) + "\n")
print(json.dumps(r, indent=1))
