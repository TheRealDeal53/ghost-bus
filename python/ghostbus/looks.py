"""What the site remembers of today: which trips have had a bus, and at what times it looked.

One snapshot cannot tell a bus that lost its GPS from a bus that never came; a day of looks can. A look is one reading of
the agency's bus positions. The site's worker takes one every 5 minutes, and an instance that finds one missing adds its own.

Shared between serverless instances through a small cache, in a way that costs the same however many people visit
(the free plan allows 200,000 writes of 8 KB a month; this makes about 20,000):
  look-<slot>   one look: [time, {day: {trip: seconds since its last report}}]. Written once per 5-minute slot, by whoever is first
  day, upto     everything up to some slot, rewritten once an hour, so that a new instance has little to read

noshow.py turns this into evidence. No numpy here: the worker starts faster without it.
"""
from __future__ import annotations

from bisect import bisect_left, insort

SLOT_S = 300
APART_S = 240          # looks closer together than this count as one
KEEP_S = 30 * 3600
ENOUGH_BUSES = 20      # with fewer reporting, the feed is broken or it is the middle of the night: no evidence of anything
MOST_SLOTS = 36        # read at most this many single looks to catch up; the hourly record covers the rest


class Memory:
    def __init__(self):
        self.seen: dict[str, dict[str, int]] = {}  # {service day: {trip: its last report}}
        self.looks: list[int] = []
        self.upto = -1                             # newest slot taken in from the shared cache

    def add(self, now: int, seen: dict[str, dict[str, int]], buses: int) -> None:
        """Take in one look: the trips with a bus at that moment, and how many buses reported in all."""
        for day, trips in seen.items():
            d = self.seen.setdefault(day, {})
            for k, ts in trips.items():
                if ts > d.get(k, 0):
                    d[k] = int(ts)
        i = bisect_left(self.looks, now)
        near = self.looks[max(0, i - 1):i + 1]
        if buses >= ENOUGH_BUSES and all(abs(now - t) >= APART_S for t in near):
            insort(self.looks, int(now))

    def between(self, a: float, b: float) -> int:
        """How many looks were taken from a until b."""
        return max(0, bisect_left(self.looks, b) - bisect_left(self.looks, a))

    def forget(self, now: float) -> None:
        for day in sorted(self.seen)[:-2]:
            del self.seen[day]
        del self.looks[:bisect_left(self.looks, now - KEEP_S)]


def on_trips(vehicles) -> dict[str, dict[str, int]]:
    """{day: {trip: last report}} from vehicles as nowcast.parse returns them."""
    out: dict[str, dict[str, int]] = {}
    for v in vehicles:
        if v["trip"] and v["start_date"]:
            d = out.setdefault(v["start_date"], {})
            d[v["trip"]] = max(d.get(v["trip"], 0), v["ts"])
    return out


def read(vp_bytes: bytes) -> tuple[int, dict, int]:
    """(time, trips with a bus, buses reporting) from the raw positions feed."""
    from google.transit import gtfs_realtime_pb2 as rt
    m = rt.FeedMessage()
    m.ParseFromString(vp_bytes)
    now = int(m.header.timestamp)
    v = [{"trip": e.vehicle.trip.trip_id, "start_date": e.vehicle.trip.start_date, "ts": int(e.vehicle.timestamp or now)} for e in m.entity if e.HasField("vehicle")]
    return now, on_trips(v), len(v)


def slot(now: float) -> int:
    return int(now // SLOT_S)


def put(cache, clock: float, now: int, seen: dict, buses: int) -> None:
    """Leave one look for the other instances. clock: when it was taken; now: the feed's own time."""
    cache.set(f"look-{slot(clock)}", [int(now), {d: {k: int(now - ts) for k, ts in t.items()} for d, t in seen.items()}, buses], {"ttl": KEEP_S, "tags": ["seen"]})


def catch_up(cache, m: Memory, now: float) -> bool:
    """Take in what others saw since this memory last looked. True when the current slot has its look."""
    here = slot(now)
    if m.upto < 0:  # a new instance: the hourly record first
        d = cache.get("day")
        if d:
            for day, trips in d["seen"].items():
                mine = m.seen.setdefault(day, {})
                for k, ts in trips.items():
                    mine[k] = max(mine.get(k, 0), ts)
            m.looks = sorted({*m.looks, *d["looks"]})
            m.upto = d["upto"]
    found = False
    for s in range(max(m.upto + 1, here - MOST_SLOTS), here + 1):
        got = cache.get(f"look-{s}")
        if got:
            t, seen, buses = got
            m.add(t, {d: {k: t - age for k, age in x.items()} for d, x in seen.items()}, buses)
            found = s == here
    m.upto = max(m.upto, here if found else here - 1)
    m.forget(now)
    return found


def take(cache, fetch, clock: float) -> str:
    """The worker's look: read the positions feed, share it, and once an hour rewrite the record of the day."""
    here = slot(clock)
    if cache.get(f"look-{here}"):
        return "already there"
    put(cache, clock, *read(fetch()))
    if here - (cache.get("upto") or 0) < 3600 // SLOT_S:
        return "looked"
    m = Memory()
    catch_up(cache, m, clock)
    cache.set("day", {"seen": m.seen, "looks": m.looks, "upto": m.upto}, {"ttl": KEEP_S, "tags": ["seen"]})
    cache.set("upto", m.upto, {"ttl": KEEP_S, "tags": ["seen"]})
    return "looked, wrote the day"
