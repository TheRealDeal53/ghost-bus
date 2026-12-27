"""The live site's API against a synthetic feed whose truth is known, and against a failing agency.

No network and no archive needed: buses are placed on real routes from the bundled schedule at a
chosen lateness, encoded as real GTFS-realtime protobuf, and served through a patched urlopen."""
import importlib
import io
import json
import math
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "deploy" / "vercel"
if not (SITE / "api" / "_nowcast.py").exists():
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


@pytest.fixture
def w(monkeypatch):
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


def status(w, t):
    return next(x["status"] for x in w.api.snapshot()["trips"] if x["trip"] == t.trip_id)


def test_every_trip_status(w):
    run, ghost, soon, fresh, late, cancel, prev = (w.pick(*r) for r in [(-1200, -900), (-1500, -900), (300, 900), (-500, -60), (-1200, -700), (-1200, -700), (-3000, -1500)])
    w.add(*run, late=120)
    w.add(*ghost, bus=False, assigned=False)
    w.add(*soon, bus=False)
    w.add(*fresh, bus=False)
    vid = w.add(*prev, late=600)
    w.add(*late, bus=False, vehicle=vid)
    w.add(*cancel, bus=False, canceled=True)
    got = [status(w, x[0]) for x in (run, ghost, soon, fresh, late, cancel)]
    assert got == ["tracked", "likely_ghost", "upcoming", "upcoming", "late_start", "canceled"]
    assert [g["trip"] for g in w.get("/api/ghosts")["ghosts"]] == [ghost[0].trip_id]


def test_what_only_looks_like_a_ghost(w):
    """Replaying the archive showed most "ghosts" were not: finished trips the feed still listed, buses with a silent GPS,
    and departures the agency already expected to be late."""
    done, silent, lost, lateknown, real = (w.pick(*r) for r in [(-2400, -1500), (-1500, -1000), (-1500, -1000), (-1500, -1000), (-1500, -1000)])
    w.add(*done, bus=False, assigned=False, upto=lambda cur: cur)      # nothing left ahead
    w.add(*silent, bus=False)                                          # a vehicle is assigned, but it is not reporting
    w.add(*lost, bus=False, assigned=False)
    w.api._seen[DAY] = {lost[0].trip_id: NOW - 900}                    # it reported 15 minutes ago
    w.add(*lateknown, late=1500, bus=False, assigned=False)
    w.add(*real, bus=False, assigned=False)
    assert [status(w, x[0]) for x in (done, silent, lost, lateknown, real)] == ["ended", "no_gps", "no_gps", "late_start", "likely_ghost"]
    assert len(w.get("/api/ghosts")["ghosts"]) == 1


def test_memory_is_shared_between_instances_and_survives_a_broken_cache(w, monkeypatch):
    box = {f"seen-{DAY}": ["elsewhere"]}
    store = types.SimpleNamespace(get=box.get, set=lambda k, v, o: box.__setitem__(k, v))
    monkeypatch.setattr(w.api, "_cache", lambda: store)
    t, sched = w.pick(-1300, -800)
    w.add(t, sched)
    w.get("/api/summary")
    assert box[f"seen-{DAY}"] == sorted(["elsewhere", t.trip_id]) and "elsewhere" in w.api._seen[DAY]
    w.api._shared["wrote"] = 0
    monkeypatch.setattr(w.api, "_cache", lambda: 1 / 0)
    w.advance(30)
    assert w.get("/api/summary")["buses_reporting"] == 1


def test_layover_is_waiting_not_early(w):
    """Regression: a bus that reached its first stop 24 min before departure was shown as '24 min early'."""
    t, sched = w.pick(500, 900)
    vid = w.add(t, sched, first_seen=NOW - 600)
    v = {x[0]: x for x in w.get("/api/vehicles")["vehicles"]}[vid]
    assert v[6] == 1 and v[5] == 0
    d = w.get(f"/api/trip?trip={t.trip_id}")
    assert d["waiting"] and d["delay_min"] == 0 and d["departs"] == int(sched[0])


def test_known_lateness_is_reported(w):
    for late in (-120, 0, 420, 1500):
        t, sched = w.pick(-1300 - max(0, late), -800 - max(0, late))
        w.add(t, sched, late=late)
        w.api._feed = {"at": 0.0}
        x = next(x for x in w.api.snapshot()["trips"] if x["trip"] == t.trip_id)
        assert abs(x["delay_s"] - late) <= 1 and abs(x["b"].gps_delay - late) < 90


def test_predictions_are_ordered_and_plausible(w):
    t, sched = w.pick(-1300, -800)
    w.add(t, sched, late=180)
    s = [x for x in w.get(f"/api/trip?trip={t.trip_id}")["stops"] if x["ours"]]
    assert len(s) >= 5
    for x in s:
        assert w.t - 60 <= x["early"] <= x["ours"] <= x["late"]
        assert abs(x["ours"] - x["official"]) < 900
    for k in ("ours", "early", "late"):  # a bus cannot reach a later stop first
        assert all(a[k] <= b[k] for a, b in zip(s, s[1:]))


def test_nan_and_zero_coordinates_never_reach_the_page(w):
    for lat in (math.nan, 0.0, 91.0):
        w.add(*w.pick(-1300, -800), lat=lat)
    good = w.add(*w.pick(-1300, -800))
    assert [v[0] for v in w.get("/api/vehicles")["vehicles"]] == [good]


@pytest.mark.parametrize("fault", ["timeout", "truncated", "html"])
def test_agency_outage_degrades_then_recovers(w, fault):
    t, sched = w.pick(-1300, -800)
    w.add(t, sched)
    stop = w.api.PACK.meta["stops"][t.stop[-3]]
    arr = lambda: next(a for a in w.get(f"/api/arrivals?stop_id={stop}&horizon_min=120")["arrivals"] if a["trip"] == t.trip_id)
    w.get("/api/summary")
    w.fail = fault
    w.advance(100, feed=False)
    s = w.get("/api/summary")                                    # last good data, honestly labelled
    assert s["buses_reporting"] == 1 and s["stale"]
    w.advance(100, feed=False)
    assert arr()["ours"] is None                                 # too old to predict from
    assert w.get("/api/health", 503)["checks"]["feed"]["ok"] is False
    w.advance(500, feed=False)
    assert "unavailable" in w.get("/api/summary", 503)["detail"]  # rather than ten-minute-old data
    w.fail = None
    w.advance(30)
    assert w.get("/api/summary")["stale"] is False


def test_an_older_feed_file_is_ignored(w):
    w.add(*w.pick(-1300, -800))
    assert w.get("/api/summary")["feed_time"] == NOW
    w.t += 30
    w.vp.header.timestamp = NOW - 300
    assert w.get("/api/summary")["feed_time"] == NOW


def test_outage_does_not_hammer_the_agency(w):
    w.add(*w.pick(-1300, -800))
    w.get("/api/summary")
    w.fail, h = "timeout", w.hits
    w.advance(30, feed=False)
    for _ in range(50):
        w.get("/api/summary")
    assert w.hits - h <= 4  # both files, one retry each, however many riders ask


def test_one_request_refreshes_and_nobody_else_waits(w):
    """Two regressions. Every refresh used to stall all requests for 1-2 s. Then a background thread did the refresh, and
    the serverless platform froze it half way: the live site reported a refresh of 91 s. So: one request does the work
    inside its own lifetime, the others get the previous snapshot at once, and no thread outlives the responses."""
    import threading
    import time
    w.add(*w.pick(-1300, -800))
    w.get("/api/summary")
    gate, normal = threading.Event(), w.api.urllib.request.urlopen
    w.api.urllib.request.urlopen = lambda *a, **k: (gate.wait(10), normal(*a, **k))[1]
    w.advance(30)
    got = []
    first = threading.Thread(target=lambda: got.append(w.get("/api/summary")["feed_time"]))
    first.start()
    while not w.api._lock.locked():
        time.sleep(.001)
    t = time.perf_counter()
    for _ in range(20):
        assert w.get("/api/summary")["feed_time"] == NOW  # the previous snapshot, at once
    assert time.perf_counter() - t < 1 and not got
    gate.set()
    first.join(5)
    assert got == [NOW + 30] and not w.api._lock.locked()  # the request that refreshed has the new data, and nothing is left running


def test_a_slow_refresh_is_not_called_healthy(w):
    w.add(*w.pick(-1300, -800))
    from_health = lambda: TestClient(w.api.app).get("/api/health").json()  # the engine check depends on where the tests run
    assert from_health()["checks"]["refresh"]["ok"]
    w.api._feed["refresh_ms"] = 91_568.0
    d = from_health()
    assert d["checks"]["refresh"]["ok"] is False and d["ok"] is False


def test_search_finds_what_was_typed():
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    r = subprocess.run(["node", str(ROOT / "python" / "tests" / "search.test.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_bad_input_is_a_clear_4xx(w):
    w.add(*w.pick(-1300, -800))
    w.get("/api/arrivals?stop_id=nope", 404)
    w.get("/api/trip?trip=%27%3Bdrop", 404)
    w.get("/api/route?route=zzz", 404)
    w.get("/api/arrivals?stop_id=431&horizon_min=9999", 422)
    c = TestClient(w.api.app)
    for sql in ("DROP TABLE positions", "", "x" * 3000):
        assert c.post("/api/query", json={"sql": sql}).status_code == 400


def test_one_bus_at_one_stop(w):
    t, sched = w.pick(-1500, -900, stops=20)
    vid = w.add(t, sched, late=180)
    i = int(np.searchsorted(sched, NOW + 900))
    stop = w.api.PACK.meta["stops"][t.stop[i]]
    d = w.get(f"/api/arrivals?stop_id={stop}&route={t.route_name}&horizon_min=120")
    assert vid and d["route"] == t.route_name and [a["trip"] for a in d["arrivals"]] == [t.trip_id]
    assert all(a["route"] == t.route_name for a in d["arrivals"])
    times = [x["time"] for x in d["scheduled"]]
    assert len(times) == 3 and times == sorted(times) and times[0] > NOW
    assert not any(abs(x - sched[i]) < 1 for x in times), "a trip already listed live is not repeated"
    assert all(a["trip"] != t.trip_id for a in w.get(f"/api/arrivals?stop_id={stop}&route=E Line")["arrivals"])
    w.get(f"/api/arrivals?stop_id={stop}&route=nope", 404)


def test_timetable_agrees_with_a_slow_reading_of_the_schedule(w):
    P, o = w.api.PACK, w.api.nc.origin(DAY)
    t, _ = w.pick(600, 3600, stops=20)
    si, on = int(t.stop[5]), P.services(DAY)
    want = sorted(o + x.start + x.off[k] for x in map(P.trip, P.ix) if x.route_name == t.route_name and on[x.svc] for k in np.nonzero(x.stop[:-1] == si)[0]
                  if o + x.start + x.off[k] > NOW)
    got = [x["time"] for x in w.api.timetable(si, w.api.route_ids(t.route_name), NOW, set())]
    assert got == want[:3]


def test_search_lists_cover_every_route_and_stop(w):
    stops, routes = (json.loads((SITE / "public" / f).read_text()) for f in ("stops.json", "routes.json"))
    P, at = w.api.PACK, {s[0]: i for i, s in enumerate(stops)}
    assert set(routes) == set(P.meta["route_names"])
    listed = {(r, i) for r, ds in routes.items() for _, ix in ds for i in ix}
    assert {i for _, i in listed} == set(range(len(stops)))
    for tid in list(P.ix)[::50]:
        t = P.trip(tid)
        assert all((t.route_name, at[P.meta["stops"][s]]) in listed for s in t.stop)


def test_metrics_exposition_parses(w):
    from prometheus_client.parser import text_string_to_metric_families
    w.add(*w.pick(-1300, -800))
    w.get("/api/summary")
    fams = {f.name: f for f in text_string_to_metric_families(TestClient(w.api.app).get("/api/metrics").text)}
    assert fams["ghostbus_buses_reporting"].samples[0].value == 1
    h = fams["ghostbus_http_request_duration_seconds"].samples
    assert any(s.name.endswith("_count") and s.labels["path"] == "/api/summary" and s.value == 1 for s in h)


def test_metrics_on_a_fresh_instance(w):
    """Regression: the first scrape of a new instance had no feed gauges; during an outage it must still answer."""
    w.add(*w.pick(-1300, -800))
    c = TestClient(w.api.app)
    assert "ghostbus_feed_age_seconds" in c.get("/api/metrics").text
    w.api._feed, w.fail = {"at": 0.0}, "timeout"
    r = c.get("/api/metrics")
    assert r.status_code == 200 and "ghostbus_feed_fetch_errors_total" in r.text


def test_site_runs_the_code_the_model_was_trained_with():
    for f in ("nowcast", "schedpack", "trees"):
        assert (SITE / "api" / f"_{f}.py").read_text() == (ROOT / "python" / "ghostbus" / f"{f}.py").read_text(), "run deploy/prepare.py"


def test_numpy_trees_match_xgboost():
    xgb = pytest.importorskip("xgboost")
    from ghostbus.trees import flatten, predict
    rng = np.random.default_rng(0)
    X = rng.normal(size=(4000, 6)).astype(np.float32)
    X[rng.random(X.shape) < .2] = np.nan
    b = xgb.train({"max_depth": 6, "objective": "reg:absoluteerror"}, xgb.DMatrix(X, np.nan_to_num(X[:, 0]) * 3 + np.nan_to_num(X[:, 1]) ** 2), 40)
    assert np.abs(predict(flatten(b), X) - b.inplace_predict(X)).max() < 1e-4
