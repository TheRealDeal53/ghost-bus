"""Score the LIVE site: did buses arrive when it said, were its alerts right, and was a "likely ghost" really one?
Appends one line to a history file and adds to per-route totals.

  minutes 0-9    record what /api/predictions tells riders (about 10 minutes ahead)
  minutes 0-45   poll the agency's feed, note when each bus reaches each stop; play imaginary commuters who get alerts
  then           compare

The scoring reads only public endpoints and shares no code with the site, so it can catch a broken deployment.

When a bus arrived is the agency's own recorded time. Some buses never get one: the feed drops the last stops of a trip
as soon as the bus finishes it. For those the arrival is when the bus's GPS first came within 60 m of the stop (it is
measured against the agency's time on the buses that have both, `gps_vs_agency_s`). Whatever is still unknown is counted,
with the reason: leaving out late buses would flatter both sides.

  python scripts/monitor.py https://ghost-bus-one.vercel.app out_dir [--minutes 45]
"""
import argparse
import json
import math
import random
import statistics
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2 as rt

FEED = "https://s3.amazonaws.com/kcm-alerts-realtime-prod/"
UA = {"User-Agent": "ghostbus-monitor/2.0"}
TZ = ZoneInfo("America/Los_Angeles")
NEAR_M = 60
ALERTS = ("canceled", "missing", "not_left", "late", "early")


def fetch(url, timeout=20):
    t = time.perf_counter()
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        b = r.read()
    return b, (time.perf_counter() - t) * 1000


def pct(v, q):
    v = sorted(v)
    return round(v[min(len(v) - 1, max(0, -(-len(v) * q // 100) - 1))], 1) if v else None


def metres(a, b):
    return 111_132 * math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(47.6)))


class Watcher:
    """What really happened, from the agency's two feeds."""

    def __init__(self, stops):
        self.stops = stops            # stop id -> (lat, lon)
        self.at_stop = {}             # (trip, day, stop_seq) -> agency's recorded arrival
        self.stop_of = {}             # (trip, day, stop_seq) -> stop id
        self.route_of = {}            # trip -> route id
        self.track = defaultdict(list)    # (trip, day) -> [(time, (lat, lon), stop_seq)]
        self.bus_of, self.trip_of = {}, defaultdict(list)  # (trip, day) -> vehicle; vehicle -> [(time, trip)]
        self.last, self.ages, self.reports, self.dup, self.now = {}, [], 0, 0, 0

    def see(self, vp, tu, now):
        self.ages.append(now - vp.header.timestamp)
        self.now = max(self.now, vp.header.timestamp)
        at = {}
        for e in vp.entity:
            v = e.vehicle
            self.reports += 1
            again = self.last.get(v.vehicle.id) == v.timestamp
            self.dup += again
            self.last[v.vehicle.id] = v.timestamp
            if v.trip.trip_id:
                k = (v.trip.trip_id, v.trip.start_date)
                at[k] = v.current_stop_sequence
                self.bus_of[k] = v.vehicle.id
                if not again:
                    self.track[k].append((v.timestamp, (v.position.latitude, v.position.longitude), v.current_stop_sequence))
            if not again:
                self.trip_of[v.vehicle.id].append((v.timestamp, v.trip.trip_id, (v.position.latitude, v.position.longitude)))
        for e in tu.entity:
            k = (e.trip_update.trip.trip_id, e.trip_update.trip.start_date)
            self.route_of[k[0]] = e.trip_update.trip.route_id
            for s in e.trip_update.stop_time_update:
                self.stop_of[(*k, s.stop_sequence)] = s.stop_id
                if s.stop_sequence < at.get(k, 0) and s.arrival.time:
                    self.at_stop[(*k, s.stop_sequence)] = s.arrival.time

    def by_gps(self, key, since):
        """First time the bus came within NEAR_M of the stop, once it was due there (routes with loops pass a stop twice)."""
        trip, day, seq = key
        p, tr = self.stops.get(self.stop_of.get(key)), self.track.get((trip, day), [])
        if p is None or not tr:
            return None
        end = tr[-1][0]  # after the trip's last report the bus may still roll the final metres under another trip or none
        pts = [(t, metres(x, p), q >= seq - 1) for t, x, q in tr if t >= since - 60]
        pts += [(t, metres(x, p), True) for t, _, x in self.trip_of.get(self.bus_of[(trip, day)], []) if end < t <= end + 300]
        for j, (t, d, due) in enumerate(pts):
            if d <= NEAR_M and due:
                if j and pts[j - 1][1] > d and t - pts[j - 1][0] <= 150:
                    t0, d0 = pts[j - 1][:2]
                    return t0 + max(0.0, d0 - NEAR_M) / (d0 - d) * (t - t0)
                return t if j else None  # already there at the first report: arrival not seen
        return None

    def arrival(self, key, since=0):
        a = self.at_stop.get(key)
        if a is not None:
            return a, "agency"
        g = self.by_gps(key, since)
        return (g, "gps") if g is not None else (None, self.why(key))

    def why(self, key):
        tr = self.track.get(key[:2])
        if not tr:
            return "bus lost its GPS"
        moved = [x for x in self.trip_of[self.bus_of[key[:2]]] if x[0] > tr[-1][0]]
        if moved:
            return "bus stopped reporting on the trip before the stop"
        return "still on the way" if self.now - tr[-1][0] < 180 else "bus lost its GPS"


class Commuters:
    """Imaginary riders with a saved commute: checked as the alert job checks real ones, and scored on what the bus did."""

    def __init__(self, base, n, seed):
        self.base, self.n, self.rng, self.list, self.failed = base, n, random.Random(seed), [], 0
        self.pool = ThreadPoolExecutor(6)

    def api(self, path, **q):
        return json.loads(fetch(f"{self.base}{path}?{urllib.parse.urlencode(q)}")[0])

    def start(self, routes, stops):
        now = datetime.now(TZ)
        kind = "weekday" if now.weekday() < 5 else ("saturday", "sunday")[now.weekday() - 5]
        lo, hi = now.timestamp() + 300, now.timestamp() + 22 * 60

        def one(pick):
            route, stop = pick
            try:
                at = [f for f in self.api("/api/commute/times", stop_id=stop, route=route)["times"].get(kind, [])
                      if lo <= now.replace(hour=int(f[:2]), minute=int(f[3:]), second=0).timestamp() <= hi]
                if not at:
                    return None
                d = self.api("/api/commute/check", stop_id=stop, route=route, at=at[0])
                return None if d["state"] == "no_service" or not lo <= d["sched"] <= hi + 600 else {"stop_id": stop, "route": route, "at": at[0], "sched": d["sched"], "trip": d["trip"], "told": None, "next": 0}
            except Exception:
                return None
        picks = []
        for _ in range(self.n * 4):
            r = self.rng.choice(sorted(routes))
            ix = self.rng.choice(routes[r])[1]
            if len(ix) > 5:
                picks.append((r, stops[self.rng.choice(ix[2:-1])][0]))
        self.list = [c for c in self.pool.map(one, picks) if c][: self.n]

    def look(self, now):
        def one(c):
            if c["told"] or now < max(c["next"], c["sched"] - 1200) or now > c["sched"] + 30:
                return
            c["next"] = now + 240
            try:
                d = self.api("/api/commute/check", stop_id=c["stop_id"], route=c["route"], at=c["at"])
                if d["state"] in ALERTS and not d["stale"]:
                    c["told"] = d["state"]
            except Exception:
                self.failed += 1
        list(self.pool.map(one, self.list))

    def score(self, w):
        out = {"commutes": len(self.list), "known": 0, "sent": Counter(), "right": Counter(), "needed": 0, "caught": 0}
        for c in self.list:
            keys = [k for k, s in w.stop_of.items() if k[0] == c["trip"] and s == c["stop_id"]]
            seen = any(k[0] == c["trip"] for k in w.track)
            t = next((a for a in (w.arrival(k)[0] for k in keys) if a is not None), None)
            if t is None and (seen or not keys):
                continue  # outcome not known
            late = None if t is None else t - c["sched"]
            out["known"] += 1
            problem = late is None or late >= 300 or late <= -120
            out["needed"] += problem
            out["caught"] += problem and c["told"] is not None
            if c["told"]:
                out["sent"][c["told"]] += 1
                out["right"][c["told"]] += {"late": late is not None and late >= 180, "early": late is not None and late <= -60, "canceled": late is None}.get(c["told"], late is None or late >= 600 or (c["told"] == "not_left" and late >= 180))
        return {**out, "sent": dict(out["sent"]), "right": {k: v for k, v in out["right"].items() if v}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("out", type=Path)
    ap.add_argument("--minutes", type=float, default=45)
    ap.add_argument("--predict-minutes", type=float, default=9)
    ap.add_argument("--commuters", type=int, default=40)
    a = ap.parse_args()
    base, start = a.base.rstrip("/"), time.time()
    a.out.mkdir(exist_ok=True)
    stops = json.loads(fetch(base + "/stops.json")[0])
    w = Watcher({s[0]: (s[2], s[3]) for s in stops})
    said, ghosts, edge, origin, errors, n, riders = {}, {}, [], [], 0, 0, Commuters(base, a.commuters, int(start))
    try:
        riders.start(json.loads(fetch(base + "/routes.json")[0]), stops)
    except Exception as e:
        print("commuters:", e, flush=True)
    while time.time() - start < a.minutes * 60:
        t0 = time.time()
        try:
            vp, tu = rt.FeedMessage(), rt.FeedMessage()
            vp.ParseFromString(fetch(FEED + "vehiclepositions.pb")[0])
            tu.ParseFromString(fetch(FEED + "tripupdates.pb")[0])
            w.see(vp, tu, t0)
        except Exception as e:
            print("feed:", e, flush=True)
        for path, sink in (("/api/summary", edge), (f"/api/arrivals?stop_id=431&monitor={n}", origin)):  # cached, then uncached
            try:
                sink.append(fetch(base + path)[1])
            except Exception as e:
                errors += 1
                print(path, e, flush=True)
        try:
            if time.time() - start < a.predict_minutes * 60 and n % 2 == 0:
                for tid, day, seq, off, ours, lo, hi in json.loads(fetch(base + "/api/predictions")[0])["predictions"]:
                    said.setdefault((tid, day, seq), (off, ours, lo, hi, t0))
            if n % 2 == 1:
                for g in json.loads(fetch(base + "/api/ghosts")[0])["ghosts"]:
                    ghosts.setdefault(g["trip"], t0)
        except Exception as e:
            errors += 1
            print("site:", e, flush=True)
        riders.look(time.time())
        n += 1
        time.sleep(max(0, 30 - (time.time() - t0)))

    found = {k: w.arrival(k, p[4]) for k, p in said.items()}
    hit = [(p, found[k][0], k) for k, p in said.items() if found[k][0] is not None]
    both = [g - w.at_stop[k] for k, p in said.items() if k in w.at_stop and (g := w.by_gps(k, p[4])) is not None]
    mae = lambda rows, j: round(statistics.fmean(abs(t - p[j]) for p, t, _ in rows) / 60, 3)
    row = {"t": int(start), "v": 2, "minutes": a.minutes, "polls": n, "errors": errors, "requests": len(edge) + len(origin) + errors,
           "edge_ms": {f"p{q}": pct(edge, q) for q in (50, 95, 99)}, "origin_ms": {f"p{q}": pct(origin, q) for q in (50, 95, 99)},
           "feed_age_s": {"p50": pct(w.ages, 50), "p95": pct(w.ages, 95)}, "duplicate_pct": round(100 * w.dup / max(1, w.reports), 1),
           "predictions": len(said), "scored": len(hit), "unresolved_pct": round(100 * (1 - len(hit) / max(1, len(said))), 1),
           "arrival_from": dict(Counter(s for t, s in found.values() if t is not None)), "unresolved_why": dict(Counter(s for t, s in found.values() if t is None)),
           "gps_vs_agency_s": {"n": len(both), "median": pct(both, 50), "within_30s_pct": round(100 * sum(abs(x) <= 30 for x in both) / max(1, len(both)))}}
    if len(hit) >= 20:
        row |= {"official_mae_min": mae(hit, 0), "ours_mae_min": mae(hit, 1), "range_coverage_pct": round(100 * statistics.fmean(p[2] <= t <= p[3] for p, t, _ in hit), 1)}
        ag = [h for h in hit if h[2] in w.at_stop]
        if len(ag) >= 20:
            row["agency_times_only"] = {"scored": len(ag), "official_mae_min": mae(ag, 0), "ours_mae_min": mae(ag, 1)}
    row["alerts"] = riders.score(w)
    # a flagged trip is only judged if we could keep watching it for 10 minutes
    g = [k for k, t in ghosts.items() if time.time() - t >= 600]
    row["ghosts"] = {"flagged": len(ghosts), "watched": len(g), "no_bus_came": sum(not any(x[0] == k for x in w.track) for k in g)}
    try:
        h = json.loads(fetch(base + "/api/health")[0])
        row |= {"version": h["version"], "model": h["model"]["exported"], "unmatched_trips_pct": h["checks"]["schedule"]["unmatched_trips_pct"], "refresh_ms": h["refresh_ms"]}
        row["watch"] = {k: v for k, v in json.loads(fetch(base + "/api/commute/stats")[0]).items() if v}
    except Exception as e:
        row["health_error"] = str(e)
    with open(a.out / "history.jsonl", "a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")

    # totals for each route since the first run, so every route's accuracy can be published once it has enough buses
    f = a.out / "routes.json"
    tot = json.loads(f.read_text()) if f.exists() else {"since": int(start), "runs": 0, "routes": {}}
    try:
        names = json.loads(fetch(base + "/api/archive")[0])["routes"]
    except Exception:
        names = {}
    for p, t, k in hit:
        r = tot["routes"].setdefault(names.get(w.route_of.get(k[0]), w.route_of.get(k[0], "?")), {"n": 0, "official_s": 0, "ours_s": 0, "in_range": 0})
        r["n"] += 1
        r["official_s"] = round(r["official_s"] + abs(t - p[0]))
        r["ours_s"] = round(r["ours_s"] + abs(t - p[1]))
        r["in_range"] += p[2] <= t <= p[3]
    tot["runs"] += 1
    tot["until"] = int(time.time())
    f.write_text(json.dumps(tot, separators=(",", ":")))
    print(json.dumps(row, indent=1))


if __name__ == "__main__":
    main()
