"""A synthetic agency whose truth is known: buses on real routes of the bundled schedule, at a chosen lateness, encoded as real
GTFS-realtime protobuf and served through a patched urlopen. Shared by the API, prediction and browser tests. No network."""
import importlib
import io
import json
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "deploy" / "vercel"
if not (SITE / "api" / "_obs.py").exists():
    pytest.skip("run deploy/prepare.py first", allow_module_level=True)
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402
from google.transit import gtfs_realtime_pb2 as rt  # noqa: E402

sys.path.insert(0, str(SITE / "api"))
NOW = 1797280200  # Mon 14 Dec 2026, 12:30 Seattle
DAY = "20261214"


class World:
    """A clock, an agency, and switches to break it."""

    def __init__(self, api):
        self.api, self.t, self.fail, self.hits = api, float(NOW), None, 0
        self.vp, self.tu = rt.FeedMessage(), rt.FeedMessage()
        for f in (self.vp, self.tu):
            f.header.gtfs_realtime_version = "2.0"
            f.header.timestamp = NOW
        self.used = set()

    def pick(self, lo, hi, stops=12):
        """A weekday trip whose start is lo..hi seconds from now (negative = already running)."""
        P, o = self.api.PACK, self.api.nc.origin(DAY)
        for tid in P.ix:
            t = P.trip(tid)
            if tid not in self.used and lo <= o + t.start - NOW <= hi and len(t.seq) >= stops and t.off[-1] > 1500 and t.dist[-1] > 5000:
                self.used.add(tid)
                return t, o + t.start + t.off
        raise AssertionError("no such trip")

    def add(self, t, sched, late=0, bus=True, vehicle=None, canceled=False, first_seen=None, on_trip=None, lat=None, assigned=True, upto=None):
        vid = vehicle or f"v{len(self.tu.entity)}"
        e = self.tu.entity.add(id=f"t{t.trip_id}")
        e.trip_update.trip.trip_id, e.trip_update.trip.start_date, e.trip_update.trip.route_id = t.trip_id, DAY, t.route
        if assigned:
            e.trip_update.vehicle.id = vid
        if canceled:
            e.trip_update.trip.schedule_relationship = 3
        cur = int(np.searchsorted(sched + late, NOW, "right"))
        for i in range(max(0, cur - 2), len(sched) if upto is None else upto(cur)):
            s = e.trip_update.stop_time_update.add(stop_sequence=int(t.seq[i]))
            s.arrival.time = int(first_seen if i == 0 and first_seen else sched[i] + late)
        if bus:
            v = self.vp.entity.add(id=vid).vehicle
            v.vehicle.id, v.timestamp = vid, NOW - 20
            tr = on_trip or t
            v.trip.trip_id, v.trip.start_date, v.trip.route_id = tr.trip_id, DAY, tr.route
            v.current_stop_sequence, v.current_status = int(t.seq[min(cur, len(sched) - 1)]), 2
            s = float(np.interp(NOW - 20 - late, sched, t.dist))
            x, y, *_, cum = self.api.PACK.shape(t.shape)
            v.position.longitude = float(np.interp(s, cum, x)) / self.api.PACK.sx[0] * self.api.PACK.shape_lon[0]
            v.position.latitude = lat if lat is not None else float(np.interp(s, cum, y)) / self.api.PACK.sy[0] * self.api.PACK.shape_lat[0]
        return vid

    def urlopen(self, req, timeout=None):
        self.hits += 1
        if self.fail == "timeout":
            raise TimeoutError("timed out")
        data = (self.vp if "vehicle" in req.full_url else self.tu).SerializeToString()
        return io.BytesIO(data[: len(data) // 2] if self.fail == "truncated" else b"<html>503</html>" if self.fail == "html" else data)

    def advance(self, s, feed=True):
        self.t += s
        if feed:
            for f in (self.vp, self.tu):
                f.header.timestamp = int(self.t)


def patched(monkeypatch):
    """The site's own code on this clock, with this agency instead of the real one."""
    sys.modules.pop("index", None)
    api = importlib.import_module("index")
    world = World(api)
    monkeypatch.setattr(api, "time", types.SimpleNamespace(time=lambda: world.t, perf_counter=__import__("time").perf_counter, sleep=lambda s: None))
    monkeypatch.setattr(api.urllib.request, "urlopen", world.urlopen)
    world.http = TestClient(api.app, raise_server_exceptions=False)
    world.get = lambda u, code=200: _get(world.http, u, code)
    return world


def _get(c, u, code):
    r = c.get(u)
    assert r.status_code == code, (u, r.status_code, r.text[:300])
    return json.loads(r.text, parse_constant=lambda x: pytest.fail(f"{u} returned {x}, which is not JSON"))


def nobody_came(w, t):
    """A morning in which the bus that should run trip t was never seen: looks every 5 minutes, all of them empty. Its earlier
    trips today must have been long enough to be looked at twice; where the run has none, the calendar is given some."""
    P, o = w.api.PACK, w.api.nc.origin(DAY)
    run, st = int(P.trip_block[P.ix[t.trip_id]]), t.start
    day = dict(w.api.RUNS(DAY))
    day[run] = [(st - 9000, st - 6000, "earlier-1"), (st - 5400, st - 2400, "earlier-2"), (st, st + int(t.off[-1]), t.trip_id)]
    w.api.RUNS = lambda d: day
    for at in range(int(o + st - 9000), int(w.t), 300):
        w.api.MEMORY.add(at, {}, 500)
