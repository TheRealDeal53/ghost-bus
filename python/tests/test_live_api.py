"""The live site's API against a synthetic feed whose truth is known, and against a failing agency.

No network and no archive needed: buses are placed on real routes from the bundled schedule at a
chosen lateness, encoded as real GTFS-realtime protobuf, and served through a patched urlopen."""
import json
import math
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

from world import DAY, NOW, World  # noqa: E402,F401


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
    assert got[0] == "tracked" and got[1] in ("likely_ghost", "overdue") and got[2:] == ["upcoming", "upcoming", "late_start", "canceled"]


def test_what_only_looks_like_a_ghost(w):
    """Replaying the archive showed most "ghosts" were not: finished trips the feed still listed, buses with a silent GPS,
    and departures the agency already expected to be late."""
    done, silent, lost, lateknown, real = (w.pick(*r) for r in [(-2400, -1500), (-1500, -1000), (-1500, -1000), (-1500, -1000), (-1500, -1000)])
    w.add(*done, bus=False, assigned=False, upto=lambda cur: cur)      # nothing left ahead
    w.add(*silent, bus=False)                                          # a vehicle is assigned, but it is not reporting
    w.add(*lost, bus=False, assigned=False)
    w.api.MEMORY.add(NOW - 900, {DAY: {lost[0].trip_id: NOW - 900}}, 500)  # it reported 15 minutes ago
    w.add(*lateknown, late=1500, bus=False, assigned=False)
    w.add(*real, bus=False, assigned=False)
    assert [status(w, x[0]) for x in (done, silent, lost, lateknown)] == ["ended", "no_gps", "no_gps", "late_start"]
    assert status(w, real[0]) in ("overdue", "likely_ghost")


def chain(w, n=3):
    """The later trips of one bus's day on a line that reports: n trips that should have run already, then one due soon."""
    P, o = w.api.PACK, w.api.nc.origin(DAY)
    for L in w.api.RUNS(DAY).values():
        past = [x for x in L if o + x[1] < NOW - 300]
        nxt = [x for x in L if NOW + 300 < o + x[0] < NOW + 1200]
        t = P.trip(nxt[0][2]) if nxt else None
        if t is not None and len(past) >= n and len(past) + 1 == L.index(nxt[0]) + 1 and w.api.NOSHOW.tracked(t.route) and len(t.seq) >= 10 and all(b - a > 1500 for a, b, _ in past[-n:]):
            return past, t, o + t.start + t.off
    raise AssertionError("no such run")


def test_a_ghost_is_known_before_it_is_due_when_its_bus_missed_earlier_trips(w):
    """The point of the no-show model: nobody ran this bus's earlier trips, so nobody will run the next one."""
    past, t, sched = chain(w)
    w.add(t, sched, bus=False, assigned=False)
    assert status(w, t) == "upcoming"                                      # one look at the network says nothing
    o = w.api.nc.origin(DAY)
    for at in range(int(o + past[0][0]), NOW, 300):                        # a morning of looks, none with a bus on them
        w.api.MEMORY.add(at, {}, 500)
    w.advance(30)
    x = next(x for x in w.api.snapshot()["trips"] if x["trip"] == t.trip_id)
    assert x["status"] == "likely_ghost" and x["risk"] > .9 and x["missed"] >= 3
    g = w.get("/api/ghosts")["ghosts"][0]
    assert g["trip"] == t.trip_id and g["minutes_overdue"] < 0 and g["trips_missed_before"] == x["missed"]
    a = next(a for a in w.get(f"/api/arrivals?stop_id={w.api.PACK.meta['stops'][t.stop[3]]}")["arrivals"] if a["trip"] == t.trip_id)
    assert a["status"] == "likely_ghost" and a["missed"] == x["missed"] and a["risk"] > .9
    # the same morning, but its bus did show up for the last trip: nothing to fear
    w.api.MEMORY.add(NOW - 400, {DAY: {past[-1][2]: NOW - 400}}, 500)
    w.advance(30)
    assert status(w, t) == "upcoming"


def test_a_line_that_runs_without_gps_is_never_called_a_ghost(w):
    P, o = w.api.PACK, w.api.nc.origin(DAY)
    dark, on = {r for r, share in w.api.NOSHOW.rates.items() if share < w.api.ns.TRACKED}, P.services(DAY)
    t = next(t for t in map(P.trip, P.ix) if t.route in dark and on[t.svc] and o + t.start < NOW - 300 and o + t.start + t.off[-1] > NOW + 360)
    w.add(t, o + t.start + t.off, bus=False, assigned=False)
    for at in range(o, NOW, 300):
        w.api.MEMORY.add(at, {}, 500)
    assert status(w, t) == "untracked" and not w.get("/api/ghosts")["ghosts"]


def test_a_dead_feed_is_not_a_city_without_buses(w):
    """With most buses silent at once the feed is broken: no trip may be called missing because of it."""
    past, t, sched = chain(w)
    w.add(t, sched, bus=False, assigned=False)
    for at in range(int(w.api.nc.origin(DAY) + past[0][0]), NOW, 300):
        w.api.MEMORY.add(at, {}, 3)                                        # hardly a bus on the feed: not evidence
    assert w.api.MEMORY.looks == [] and status(w, t) == "upcoming"
    for _ in range(40):
        w.add(*w.pick(-1500, -700), bus=False, assigned=False)
    w.advance(30)
    assert not w.get("/api/ghosts")["ghosts"]


def test_memory_is_shared_between_instances_and_survives_a_broken_cache(w, monkeypatch):
    looks, box = w.api.looks, {}
    store = types.SimpleNamespace(get=box.get, set=lambda k, v, o: box.__setitem__(k, json.loads(json.dumps(v))))
    monkeypatch.setattr(w.api, "_cache", lambda: store)
    looks.put(store, NOW - 600, NOW - 610, {DAY: {"elsewhere": NOW - 640}}, 500)     # another instance, ten minutes ago
    t, sched = w.pick(-1300, -800)
    w.add(t, sched)
    w.advance(200)                                                         # late in the 5-minute slot, and nobody has looked yet
    w.get("/api/summary")
    assert w.api.MEMORY.seen[DAY]["elsewhere"] == NOW - 640 and NOW - 610 in w.api.MEMORY.looks
    mine = box[f"look-{looks.slot(w.t)}"]
    assert t.trip_id in mine[1][DAY]
    writes = len(box)
    for _ in range(20):                                                    # however many riders ask, the slot is written once
        w.t += 1
        w.get("/api/summary")
    assert len(box) == writes
    monkeypatch.setattr(w.api, "_cache", lambda: 1 / 0)
    w.advance(300)
    assert w.get("/api/summary")["buses_reporting"] == 1


def test_the_worker_keeps_the_memory_and_a_new_instance_reads_little(w):
    looks, box, reads = w.api.looks, {}, []
    store = types.SimpleNamespace(get=lambda k: (reads.append(k), box.get(k))[1], set=lambda k, v, o: box.__setitem__(k, json.loads(json.dumps(v))))

    def feed(at, trips):
        m = rt.FeedMessage()
        m.header.gtfs_realtime_version, m.header.timestamp = "2.0", at
        for k in range(30):
            v = m.entity.add(id=str(k)).vehicle
            v.timestamp = at - 15
            if k < len(trips):
                v.trip.trip_id, v.trip.start_date = trips[k], DAY
        return m.SerializeToString()
    said = [looks.take(store, lambda: feed(at - 5, [f"trip{(at - NOW) // 1800}"]), at) for at in range(NOW, NOW + 5 * 3600, 300)]
    assert said.count("looked, wrote the day") == 5 and looks.take(store, lambda: 1 / 0, NOW + 5 * 3600 - 300) == "already there"
    reads.clear()
    m = looks.Memory()
    assert looks.catch_up(store, m, NOW + 5 * 3600 - 300)
    assert len(m.seen[DAY]) == 10 and len(m.looks) == 60 and len(reads) <= 14
    assert m.between(NOW, NOW + 3600) == 12


def test_rider_reports_are_checked_kept_and_read_back(w, monkeypatch):
    """The whole path, on the platform's own queue service run locally."""
    import socket
    import threading

    import uvicorn
    from vercel.queue.embedded import create_embedded_queue_app
    from vercel.queue.sync import ALL_DEPLOYMENTS, QueueClient
    t, sched = w.pick(-1300, -800)
    w.add(t, sched)
    w.get("/api/summary")
    c, i = TestClient(w.api.app), int(np.searchsorted(sched, NOW)) - 1
    ok = {"id": "0123456789abcdef", "stop_id": w.api.PACK.meta["stops"][t.stop[i]], "trip": t.trip_id, "day": DAY, "came": True, "said": "tracked", "due": int(sched[i])}
    post = lambda **k: c.post("/api/report", json={**ok, **k}).status_code
    assert post() == 501 and w.get("/api/reports")["reports"] == []         # a copy of the site without a queue

    with socket.create_server(("127.0.0.1", 0)) as s:
        server = uvicorn.Server(uvicorn.Config(create_embedded_queue_app(), log_level="error"))
        th = threading.Thread(target=server.run, kwargs={"sockets": [s]}, daemon=True)
        th.start()
        url = f"http://127.0.0.1:{s.getsockname()[1]}"
        monkeypatch.setattr(w.api, "report_queue", lambda: QueueClient(base_url=url, token="local-token", region="iad1", deployment=ALL_DEPLOYMENTS))
        w.api._reported.clear()
        assert [post(), post(), post(id="f" * 16, came=False)] == [204, 204, 204]
        assert [post(trip="nope"), post(stop_id="nope"), post(due=NOW - 7200), post(day="20250101"), post(id="x"), post(said="hello")] == [404, 404, 400, 400, 422, 422]
        for _ in range(2):                                                  # reading takes nothing away
            r = w.get("/api/reports")["reports"]
            assert sorted((x["id"], x["came"]) for x in r) == [("0123456789abcdef", True), ("f" * 16, False)]
        assert r[0]["route"] == t.route_name and r[0]["gps_today"] is True
        assert set(r[0]) == {*ok, "at", "route", "gps_today", "status_now"}  # nothing about who sent it
        probe = "00000000deadbeef"                                          # the check after a deploy: kept, but never counted as a rider
        assert post(id=probe) == 204 and len(w.get("/api/reports")["reports"]) == 2
        assert [x["id"] for x in w.get(f"/api/reports?probe={probe}")["reports"]] == [probe]
        assert [post(id=f"{k:016x}") for k in range(40)].count(429) >= 10   # nobody can fill the queue
        server.should_exit = True
        th.join(5)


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


def test_search_and_wording_in_the_browser_code():
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    for t in ("search", "verdict"):
        r = subprocess.run(["node", str(ROOT / "python" / "tests" / f"{t}.test.js")], capture_output=True, text=True)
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
    for f in ("nowcast", "noshow", "looks", "schedpack", "trees", "commute", "obs"):
        assert (SITE / "api" / f"_{f}.py").read_text() == (ROOT / "python" / "ghostbus" / f"{f}.py").read_text(), "run deploy/prepare.py"


def test_numpy_trees_match_xgboost():
    xgb = pytest.importorskip("xgboost")
    from ghostbus.trees import flatten, predict
    rng = np.random.default_rng(0)
    X = rng.normal(size=(4000, 6)).astype(np.float32)
    X[rng.random(X.shape) < .2] = np.nan
    b = xgb.train({"max_depth": 6, "objective": "reg:absoluteerror"}, xgb.DMatrix(X, np.nan_to_num(X[:, 0]) * 3 + np.nan_to_num(X[:, 1]) ** 2), 40)
    assert np.abs(predict(flatten(b), X) - b.inplace_predict(X)).max() < 1e-4
