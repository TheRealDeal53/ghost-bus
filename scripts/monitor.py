"""Score the LIVE site: did buses arrive when it said? Appends one line to a history file.

For the first part of the run it records what /api/predictions tells riders (about 10 minutes
ahead). Meanwhile it polls the agency's feed and notes when each bus passes each stop. Then it
compares, and also records latency as a visitor sees it and feed quality. The scoring reads
only public endpoints and shares no code with the model, so it can catch a broken deployment.

Fairness: a bus still on its way when the run ends has no arrival time yet. Those are counted
(`unresolved_pct`), because leaving out late buses flatters both sides.

  python scripts/monitor.py https://ghost-bus-one.vercel.app history.jsonl [--minutes 27]
"""
import argparse
import json
import statistics
import time
import urllib.request

from google.transit import gtfs_realtime_pb2 as rt

FEED = "https://s3.amazonaws.com/kcm-alerts-realtime-prod/"
UA = {"User-Agent": "ghostbus-monitor/1.0"}


def fetch(url, timeout=20):
    t = time.perf_counter()
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        b = r.read()
    return b, (time.perf_counter() - t) * 1000


def pct(v, q):
    v = sorted(v)
    return round(v[min(len(v) - 1, max(0, -(-len(v) * q // 100) - 1))], 1) if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("out")
    ap.add_argument("--minutes", type=float, default=27)
    ap.add_argument("--predict-minutes", type=float, default=9)
    a = ap.parse_args()
    base, start = a.base.rstrip("/"), time.time()
    said, passed, last, ages = {}, {}, {}, []
    edge, origin, errors, reports, dup, n = [], [], 0, 0, 0, 0
    while time.time() - start < a.minutes * 60:
        t0 = time.time()
        try:
            vp, tu = rt.FeedMessage(), rt.FeedMessage()
            vp.ParseFromString(fetch(FEED + "vehiclepositions.pb")[0])
            tu.ParseFromString(fetch(FEED + "tripupdates.pb")[0])
            ages.append(t0 - vp.header.timestamp)
            at = {}
            for e in vp.entity:
                v = e.vehicle
                reports += 1
                dup += last.get(v.vehicle.id) == v.timestamp
                last[v.vehicle.id] = v.timestamp
                if v.trip.trip_id:
                    at[(v.trip.trip_id, v.trip.start_date)] = v.current_stop_sequence
            for e in tu.entity:
                k = (e.trip_update.trip.trip_id, e.trip_update.trip.start_date)
                for s in e.trip_update.stop_time_update:
                    if s.stop_sequence < at.get(k, 0) and s.arrival.time:
                        passed[(*k, s.stop_sequence)] = s.arrival.time
        except Exception as e:
            print("feed:", e, flush=True)
        for path, sink in (("/api/summary", edge), (f"/api/arrivals?stop_id=431&monitor={n}", origin)):  # cached, then uncached
            try:
                sink.append(fetch(base + path)[1])
            except Exception as e:
                errors += 1
                print(path, e, flush=True)
        if time.time() - start < a.predict_minutes * 60 and n % 2 == 0:
            try:
                for tid, day, seq, off, ours, lo, hi in json.loads(fetch(base + "/api/predictions")[0])["predictions"]:
                    said.setdefault((tid, day, seq), (off, ours, lo, hi))
            except Exception as e:
                errors += 1
                print("predictions", e, flush=True)
        n += 1
        time.sleep(max(0, 30 - (time.time() - t0)))
    hit = [(p, passed[k]) for k, p in said.items() if k in passed]
    row = {"t": int(start), "polls": n, "errors": errors, "requests": len(edge) + len(origin) + errors,
           "edge_ms": {f"p{q}": pct(edge, q) for q in (50, 95, 99)}, "origin_ms": {f"p{q}": pct(origin, q) for q in (50, 95, 99)},
           "feed_age_s": {"p50": pct(ages, 50), "p95": pct(ages, 95)}, "duplicate_pct": round(100 * dup / max(1, reports), 1),
           "predictions": len(said), "scored": len(hit), "unresolved_pct": round(100 * (1 - len(hit) / max(1, len(said))), 1)}
    if len(hit) >= 20:
        row |= {"official_mae_min": round(statistics.fmean(abs(t - p[0]) for p, t in hit) / 60, 3),
                "ours_mae_min": round(statistics.fmean(abs(t - p[1]) for p, t in hit) / 60, 3),
                "range_coverage_pct": round(100 * statistics.fmean(p[2] <= t <= p[3] for p, t in hit), 1)}
    try:
        h = json.loads(fetch(base + "/api/health")[0])
        row |= {"version": h["version"], "model": h["model"]["exported"], "unmatched_trips_pct": h["checks"]["schedule"]["unmatched_trips_pct"]}
    except Exception as e:
        row["health_error"] = str(e)
    with open(a.out, "a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")
    print(json.dumps(row, indent=1))


if __name__ == "__main__":
    main()
