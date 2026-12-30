"""Features and live interpretation of ONE pair of GTFS-realtime snapshots (numpy only).

This module is the single source of truth for training (nowcast_train.py) and serving
(deploy/vercel): the site copies it verbatim, so there is no train/serve skew. It keeps no
state between polls, because a serverless function has none. History still gets in: the
feed itself retains the observed times of the last stops a bus has passed, and `Habits`
holds what past days showed about each line, stop and stretch of road.

How the delay is read matters. For a bus waiting at its first stop the feed reports when it
*pulled in*, so "24 min early" only means a 24-minute layover. `observed` therefore ignores
the first stop, and a bus that has not left yet is `at_terminal`, never "early".
"""
from __future__ import annotations

import datetime as dt
import math
import zlib
from zoneinfo import ZoneInfo

import numpy as np

TZ = ZoneInfo("America/Los_Angeles")
HORIZON_S = 30 * 60
FEATURES = [
    "h_official", "h_sched", "official_delay", "next_delay", "delay_gain",          # what the agency says
    "obs_delay", "obs_trend", "obs_age", "obs_minus_official",                      # what the last passed stop shows
    "gps_delay", "gps_minus_official", "off_route_m", "report_age",                 # what GPS shows
    "dist_km", "dist_next_km", "stops_ahead", "frac_done", "stopped", "at_terminal", "to_departure",
    "sched_run", "official_speed", "sched_speed",
    "route_delay", "net_delay", "net_obs_minus_official", "hour_sin", "hour_cos",   # the rest of the fleet, now
    "lead_delay", "lead_minus_own", "lead_gap_km",                                  # the bus directly ahead
]
HABITS = [                                                                          # what past days showed, see Habits
    "err_line", "err_line_hour", "err_stop", "err_stop_ahead", "err_between",       # how wrong the agency usually is here
    "late_there", "late_here", "late_change",                                       # how late buses usually are
]
_origin: dict[str, int] = {}


def origin(yyyymmdd: str) -> int:
    """GTFS time zero: noon minus 12 h on the service day (correct across DST changes)."""
    o = _origin.get(yyyymmdd)
    if o is None:
        o = _origin[yyyymmdd] = int(dt.datetime.strptime(yyyymmdd, "%Y%m%d").replace(hour=12, tzinfo=TZ).timestamp()) - 43200
    return o


class Bus:
    """One tracked trip, as understood from a single snapshot."""
    __slots__ = ("trip", "sched", "now", "report_age", "cur", "stopped", "eta", "ok", "future", "obs_delay", "obs_trend",
                 "obs_age", "s", "off_route", "gps_delay", "next_delay", "at_terminal", "to_departure")


def read_bus(pack, trip_id, start_date, stops, lat, lon, report_ts, stop_seq, stopped, now) -> Bus | None:
    """stops: [(stop_sequence, epoch or None)] from TripUpdates, in order, SKIPPED ones omitted."""
    t = pack.trip(trip_id)
    if t is None or not start_date or stop_seq is None:
        return None
    b = Bus()
    b.trip, b.now, b.report_age, b.stopped = t, now, max(0, now - report_ts), stopped
    b.sched = origin(start_date) + t.start + t.off
    n = len(t.seq)
    b.cur = min(n - 1, int(np.searchsorted(t.seq, stop_seq)))
    b.eta = np.full(n, np.nan)
    for q, a in stops:
        if a:
            k = int(np.searchsorted(t.seq, q))
            if k < n and t.seq[k] == q:
                b.eta[k] = a
    has = np.isfinite(b.eta)
    ix = np.arange(n)
    passed = has & ((ix < b.cur) | ((ix == b.cur) & bool(stopped))) & (b.eta <= now + 5)
    b.future = np.nonzero(has & (ix >= b.cur) & ~passed & (b.eta > now))[0]
    b.at_terminal = bool(b.cur == 0 or (b.cur == 1 and not (passed & (ix >= 1)).any() and now < b.sched[0]))
    # observed lateness: last passed stop, never the first one (that time is a layover arrival)
    p = np.nonzero(passed & (ix >= 1))[0]
    d = b.eta[p] - b.sched[p]
    b.obs_delay = float(d[-1]) if len(p) else math.nan
    b.obs_trend = float(d[-1] - d[-2]) if len(p) > 1 else math.nan
    b.obs_age = float(now - b.eta[p[-1]]) if len(p) else math.nan
    b.to_departure = float(b.sched[0] - now) if b.at_terminal else 0.0
    # GPS lateness: where the schedule says the bus should have been when it reported
    lo = t.dist[max(0, b.cur - 2)] - 200
    hi = t.dist[min(n - 1, b.cur + 1)] + 200
    b.s, b.off_route = pack.project(t.shape, lat, lon, lo, hi)
    b.gps_delay = float(report_ts - np.interp(b.s, t.dist, b.sched)) if b.off_route < 150 else math.nan
    if b.at_terminal:
        b.gps_delay = max(0.0, b.gps_delay) if math.isfinite(b.gps_delay) else 0.0
    b.next_delay = float(b.eta[b.future[0]] - b.sched[b.future[0]]) if len(b.future) else math.nan
    return b


def current_delay(b: Bus) -> float | None:
    """The one lateness number shown to riders (s): next upcoming stop, never the layover."""
    if b.at_terminal:  # it cannot be early before it leaves; it is late once it should have left
        return max(0.0, b.next_delay if math.isfinite(b.next_delay) else 0.0, b.now - b.sched[0])
    for v in (b.next_delay, b.obs_delay, b.gps_delay):
        if math.isfinite(v):
            return v
    return None


def lateness(b: Bus) -> float:
    return b.obs_delay if math.isfinite(b.obs_delay) else b.gps_delay


def context(buses: list[Bus]) -> dict:
    """What the rest of the fleet is experiencing at this moment.

    surprise = observed lateness minus the lateness the agency predicts for the next stop:
    positive where its predictions are currently optimistic."""
    by, al, res = {}, [], []
    for b in buses:
        L = lateness(b)
        if b.at_terminal or not math.isfinite(L):
            continue
        r = L - b.next_delay if math.isfinite(b.next_delay) else 0.0
        by.setdefault((b.trip.route, b.trip.dir), []).append((b.s, L, b.trip.trip_id))
        al.append(L)
        res.append(r)
    for v in by.values():
        v.sort()
    return {"route": by, "net": float(np.median(al)) if al else 0.0, "net_res": float(np.median(res)) if res else 0.0}


def features(b: Bus, ctx: dict, horizon_s: float = HORIZON_S) -> tuple[np.ndarray, np.ndarray]:
    """(index of each future stop within the horizon, one feature row per stop)."""
    k = b.future[b.eta[b.future] - b.now <= horizon_s]
    m = len(k)
    if m == 0:
        return k, np.empty((0, len(FEATURES)), np.float32)
    t, now = b.trip, b.now
    off_d = b.eta[k] - b.sched[k]
    dist = np.maximum(0.0, t.dist[k] - b.s)
    h = np.maximum(b.eta[k] - now, 1.0)
    run = np.maximum(b.sched[k] - np.interp(b.s, t.dist, b.sched), 1.0)
    peers = [p for p in ctx["route"].get((t.route, t.dir), ()) if p[2] != t.trip_id]  # other buses only
    rd = sum(p[1] for p in peers) / len(peers) if peers else math.nan
    lead = next((p for p in peers if p[0] > b.s + 50), None)
    ld, lg = (lead[1], (lead[0] - b.s) / 1000) if lead else (math.nan, math.nan)
    own = lateness(b)
    lt = dt.datetime.fromtimestamp(now, TZ)
    hr = 2 * math.pi * (lt.hour + lt.minute / 60) / 24
    c = lambda v: np.full(m, v, float)
    X = np.stack([
        h / 60, (b.sched[k] - now) / 60, off_d / 60, c(b.next_delay / 60), (off_d - b.next_delay) / 60,
        c(b.obs_delay / 60), c(b.obs_trend / 60), c(b.obs_age / 60), c(b.obs_delay / 60) - off_d / 60,
        c(b.gps_delay / 60), c(b.gps_delay / 60) - off_d / 60, c(min(b.off_route, 500.0)), c(b.report_age / 60),
        dist / 1000, c(max(0.0, t.dist[b.cur] - b.s) / 1000), (k - b.cur).astype(float), c(b.s / max(t.dist[-1], 1.0)),
        c(float(b.stopped)), c(float(b.at_terminal)), c(b.to_departure / 60),
        run / 60, dist / h, dist / run,
        c(rd / 60), c(ctx["net"] / 60), c(ctx["net_res"] / 60), c(math.sin(hr)), c(math.cos(hr)),
        c(ld / 60), c((ld - own) / 60), c(lg),
    ], axis=1).astype(np.float32)
    return k, X


number = lambda x: int(x) if x.isdigit() and len(x) < 7 else 1_000_000 - 1 - zlib.crc32(x.encode()) % 400_000  # 20 bits, stable when the schedule changes


def local_hour(now) -> np.ndarray:
    """Seattle clock hour. Its offset is whole hours, so every moment within one UTC hour shares it."""
    u, i = np.unique(np.asarray(now, np.int64) // 3600, return_inverse=True)
    return np.array([dt.datetime.fromtimestamp(int(x) * 3600, TZ).hour for x in u], np.int64)[i].reshape(np.shape(now))


def habit_keys(route, way, stop, here, h_min, now) -> dict[str, np.ndarray]:
    """One integer per row and table. route, stop, here: the agency's own ids as numbers; way: direction;
    here: the stop the bus is at or heading to; h_min: minutes ahead by the agency's time; now: epoch seconds."""
    r, s, c = (np.asarray(x, np.int64) for x in (route, stop, here))
    hour = local_hour(now)
    line, at = r * 2 + way, s << 20 | r
    part = np.minimum(hour // 4, 5)
    return {"err_line": line, "err_line_hour": line * 24 + hour, "err_stop": at, "err_stop_ahead": at * 8 + np.minimum(np.asarray(h_min) // 6, 5).astype(np.int64),
            "err_between": c << 40 | at, "late_there": at * 8 + part, "late_here": (c << 20 | r) * 8 + part}


class Habits:
    """Averages over past days, pulled towards the overall average where there is little data.

    tables: {name: (sorted keys, value for each key, value for a key never seen)}. late_there and late_here share one table."""

    def __init__(self, tables: dict):
        self.t = tables

    def look(self, name: str, key) -> np.ndarray:
        k, v, other = self.t["late_there" if name == "late_here" else name]
        i = np.minimum(np.searchsorted(k, key), len(k) - 1)
        return np.where(k[i] == key, v[i], other).astype(np.float32)

    def columns(self, keys: dict[str, np.ndarray]) -> np.ndarray:
        c = [self.look(n, keys[n]) for n in HABITS[:-1]]
        c = np.broadcast_arrays(*c)  # for one bus, the line and the place it is at are single values
        return np.stack([*c, c[-2] - c[-1]], axis=1)

    def of(self, b: Bus, k: np.ndarray, stop_ids: list) -> np.ndarray:
        """The habit columns for one live bus; k as returned by features()."""
        t = b.trip
        return self.columns(habit_keys(number(t.route), t.dir, [number(stop_ids[t.stop[i]]) for i in k], number(stop_ids[t.stop[b.cur]]), (b.eta[k] - b.now) / 60, b.now))

    def arrays(self) -> dict:
        return {f"habit.{n}.{p}": x for n, (k, v, o) in self.t.items() for p, x in (("key", k), ("value", v.astype(np.float32)), ("other", np.float32(o)))}

    @classmethod
    def load(cls, z) -> "Habits":
        names = {k.split(".")[1] for k in z.files if k.startswith("habit.")}
        return cls({n: tuple(z[f"habit.{n}.{p}"] for p in ("key", "value", "other")) for n in names})


def plausible(lat: float, lon: float) -> bool:
    """Inside the service area. False for 0,0 and for NaN, both of which the feed sends for 'no fix'."""
    return 46.8 < lat < 48.4 and -123.2 < lon < -121.0


def parse(vp_bytes: bytes, tu_bytes: bytes):
    """Decode both feeds once: (vp time, tu time, vehicles by id, trip updates)."""
    from google.transit import gtfs_realtime_pb2 as rt
    vp, tu = rt.FeedMessage(), rt.FeedMessage()
    vp.ParseFromString(vp_bytes)
    tu.ParseFromString(tu_bytes)
    veh = {}
    for e in vp.entity:
        v = e.vehicle
        if e.HasField("vehicle") and plausible(v.position.latitude, v.position.longitude):
            veh[v.vehicle.id or e.id] = {
                "id": v.vehicle.id or e.id, "lat": v.position.latitude, "lon": v.position.longitude,
                "trip": v.trip.trip_id or None, "start_date": v.trip.start_date or None, "route": v.trip.route_id or None,
                "ts": int(v.timestamp or vp.header.timestamp), "stopped": v.current_status == 1,
                "seq": v.current_stop_sequence if v.HasField("current_stop_sequence") else None,
                "full": v.occupancy_status if v.HasField("occupancy_status") else None}  # 0 empty, 1 many seats, 2 few seats, 3 standing room
    ups = []
    for e in tu.entity:
        if not e.HasField("trip_update"):
            continue
        t = e.trip_update
        stops = []
        for s in t.stop_time_update:
            ev = s.arrival if s.HasField("arrival") else (s.departure if s.HasField("departure") else None)
            if ev is not None and ev.time and s.schedule_relationship != 1:  # 1 = SKIPPED
                stops.append((s.stop_sequence, int(ev.time)))
        ups.append({"trip": t.trip.trip_id, "start_date": t.trip.start_date, "route": t.trip.route_id,
                    "vehicle": t.vehicle.id or None, "canceled": t.trip.schedule_relationship == 3, "stops": stops})
    return int(vp.header.timestamp), int(tu.header.timestamp), veh, ups


def buses_in(pack, now, veh, ups) -> dict:
    """{(trip, start_date): Bus} for every predicted trip that a vehicle is reporting on."""
    on = {(v["trip"], v["start_date"]): v for v in veh.values() if v["trip"]}
    out = {}
    for u in ups:
        v = on.get((u["trip"], u["start_date"]))
        if v is None or u["canceled"]:
            continue
        b = read_bus(pack, u["trip"], u["start_date"], u["stops"], v["lat"], v["lon"], v["ts"], v["seq"], v["stopped"], now)
        if b is not None:
            out[(u["trip"], u["start_date"])] = b
    return out
