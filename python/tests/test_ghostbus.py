"""Python-side tests: geometry, Kalman tracking, ghost classification, the
GhostDB client, explanation wording and the bunching simulator."""
import math
import time

import numpy as np
import pytest

from ghostbus.db import GhostDB, GhostDBError
from ghostbus.geo import Polyline, haversine_m
from ghostbus.predict import LatenessKF


def test_polyline_projection_and_windowing():
    # an out-and-back shape: the windowed projection must pick the correct leg
    lat = np.array([47.60, 47.61, 47.62, 47.61, 47.60])
    lon = np.array([-122.30, -122.30, -122.30, -122.3001, -122.3001])
    p = Polyline(lat, lon)
    assert p.length == pytest.approx(4 * 1111, rel=0.02)
    out_leg, _ = p.project(47.605, -122.30005, lo=0, hi=1500)
    back_leg, _ = p.project(47.605, -122.30005, lo=3000, hi=4500)
    assert out_leg < 1000 < 3000 < back_leg
    la, lo = p.point_at(p.length / 4)
    assert haversine_m(la, lo, 47.61, -122.30) < 5


def test_kalman_picks_up_growing_lateness():
    # mechanism: with trend process noise enabled, a stall (lateness +1 s/s) is
    # tracked with bounded lag and shows up as a positive trend
    kf = LatenessKF(60.0, q=2e-5, tau=600.0)
    kf.t = 0
    for t in range(30, 601, 30):
        kf.predict(t)
        kf.update(60.0 + t, 20.0**2)
    assert 560 < kf.x[0] <= 670
    assert kf.x[1] > 0.5
    # tuned defaults (trend almost off, chosen on held-out data) still follow the level
    kf = LatenessKF(60.0)
    kf.t = 0
    for t in range(30, 601, 30):
        kf.predict(t)
        kf.update(60.0 + t, 20.0**2)
    assert kf.x[0] > 560


def test_kalman_rejects_outlier():
    kf = LatenessKF(100.0)
    kf.t = 0
    for t in range(30, 301, 30):
        kf.predict(t)
        kf.update(100.0, 15.0**2)
    kf.predict(330)
    assert kf.update(5000.0, 15.0**2) is False  # GPS/map-matching glitch gated out
    assert kf.x[0] == pytest.approx(100, abs=10)


def test_ghostdb_roundtrip(tmp_path):
    with GhostDB(tmp_path / "db") as db:
        now = int(time.time() * 1000)
        db.append([{"ts_ms": now + i * 30000, "vehicle": f"v{i % 3}", "route": "R1" if i % 2 else "R2", "trip": "t1",
                    "lat": 47.6, "lon": -122.3, "speed": None, "delay": None if i == 0 else i * 10, "stop_seq": i}
                   for i in range(100)])
        r = db.query("SELECT route, count(*), count(delay), max(delay) FROM positions GROUP BY route ORDER BY route")
        assert r.rows == [("R1", 50, 50, 990), ("R2", 50, 49, 980)]
        assert "partition prune" in db.explain("SELECT count(*) FROM positions WHERE route = 'R1'")
        with pytest.raises(GhostDBError):
            db.query("SELECT nope FROM positions")
    with GhostDB(tmp_path / "db") as db:  # persisted through the WAL
        assert db.query("SELECT count(*) FROM positions").rows == [(100,)]


def test_ghost_classification(tmp_path):
    from ghostbus.ghosts import GhostTracker
    from ghostbus.realtime import StopPred, TripPred, VehiclePos
    from ghostbus.store import Store

    class FakeGTFS:
        trip_start, trip_end = {}, {}

    store = Store(tmp_path / "s.sqlite")
    tr = GhostTracker(FakeGTFS(), store)
    t0 = 1_800_000_000
    mk = lambda trip, veh: TripPred(trip, "R", "20270115", veh, False, None,
                                    [StopPred(1, "s1", t0 + 300, 0, False), StopPred(9, "s9", t0 + 2400, 0, False)])
    for t in range(t0 - 600, t0 + 1500, 60):
        tr.on_predictions(t, [mk("ghost", "busA"), mk("late", "busB"), mk("ran", "busC")])
        tr.on_positions(t, [VehiclePos("busB", "other", "R", "20270115", 0, 47.6, -122.3, t, 1, "", 0, None, None),
                            VehiclePos("busC", "ran", "R", "20270115", 0, 47.6, -122.3, t, 1, "", 0, None, None)])
        open_ghosts = tr.evaluate(t)
    kinds = {r["trip_id"]: r["kind"] for r in store.q("SELECT trip_id, kind FROM ghosts")}
    assert kinds == {"ghost": "ghost", "late": "late_start"}
    assert [g["trip_id"] for g in open_ghosts] == ["ghost"]


def test_late_phrase():
    from ghostbus.explain import _late_phrase

    assert _late_phrase(-300) == "About 5 min early"
    assert _late_phrase(660) == "About 11 min late"
    assert _late_phrase(20) == "On time"


def test_holding_rule_reduces_bunching():
    from functools import partial

    from ghostbus.holding import SimConfig, evaluate, policy_headway, policy_none

    cfg = SimConfig(n_stops=20, n_buses=6, hours=2.0, warmup_h=0.5)
    seeds = np.arange(8)
    none = evaluate(cfg, policy_none, None, seeds)
    rule = evaluate(cfg, partial(policy_headway, cfg=cfg), None, seeds)
    assert none["headway_cv"] > 0.3            # bunching emerges without control
    assert rule["headway_cv"] < none["headway_cv"]
    assert rule["avg_wait_s"] < none["avg_wait_s"]


def test_local_backend_tool_roundtrip():
    """The free Ollama backend turns tool calls and results into the right chat messages."""
    import asyncio
    import json as _json

    import httpx

    from ghostbus.agent import LocalBackend

    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = _json.loads(req.content)
        seen.append(body)
        if len(seen) == 1:
            return httpx.Response(200, json={"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "next_bus", "arguments": {"stop": "3rd & Pike"}}}]}})
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "The 7 is 4 min away."}})

    tools = [{"name": "next_bus", "description": "the next bus", "schema": {"type": "object",
              "properties": {"stop": {"type": "string"}}, "required": ["stop"]}}]
    b = LocalBackend(tools, "Be brief.", model="test-model")
    b.http = httpx.AsyncClient(base_url="http://ollama", transport=httpx.MockTransport(handler))

    async def go():
        msgs = b.start("when is the 7 at 3rd & Pike?")
        msgs, text, calls = await b.turn(msgs)
        assert calls == [{"id": "call_0", "name": "next_bus", "input": {"stop": "3rd & Pike"}}]
        msgs = b.results(msgs, [(calls[0], "4 min", False), (calls[0], "Which stop?", True)])
        msgs, text, calls = await b.turn(msgs)
        return msgs, text, calls

    msgs, text, calls = asyncio.run(go())
    assert text == "The 7 is 4 min away." and calls == []
    assert seen[0]["tools"][0]["function"]["parameters"]["required"] == ["stop"] and seen[0]["messages"][0] == {"role": "system", "content": "Be brief."}
    ok, bad = seen[1]["messages"][-2:]
    assert (ok["role"], ok["tool_name"], ok["content"]) == ("tool", "next_bus", "4 min") and bad["content"] == "ERROR: Which stop?"
    assert seen[1]["messages"][-3]["tool_calls"]      # the assistant's own tool call is echoed back


def test_predictor_separates_service_days():
    """The same trip_id runs every day: a new start_date must start a fresh trip state,
    or yesterday's trajectory leaks into today's ground truth (a real bug, found on a
    multi-day archive)."""
    from types import SimpleNamespace

    from ghostbus.predict import Predictor
    from ghostbus.realtime import VehiclePos

    sched = SimpleNamespace(stop_dist=np.array([0.0, 1000.0]), arr_sec=np.array([43200, 43500]), route_id="7",
                            shape_id="s", stop_seq=np.array([1, 2]), stop_ids=np.array(["a", "b"]))
    shape = Polyline(np.array([47.60, 47.609]), np.array([-122.30, -122.30]))
    gtfs = SimpleNamespace(schedule=lambda tid: sched, shape=lambda sid: shape)
    p = Predictor(gtfs, keep_finished=True)
    p._origin_for = lambda d: {"20261201": 1_796_000_000, "20261202": 1_796_086_400}[d]

    def vp(date, ts):
        return VehiclePos(vehicle="v1", trip_id="T", route_id="7", start_date=date, direction=0, lat=47.6045,
                          lon=-122.30, ts=ts, stop_seq=None, stop_id="", status=0, speed=None, bearing=None)

    day1 = p.observe(vp("20261201", 1_796_043_300))
    day2 = p.observe(vp("20261202", 1_796_129_700))
    assert day1 is not day2 and day2.start_date == "20261202" and len(day2.traj) == 1
    assert p.finished == [day1] and p.trips["T"] is day2


def test_grpc_streams_query_results(tmp_path):
    """Results streamed over gRPC in small batches equal a direct query."""
    from ghostbus import grpc_server

    db = GhostDB(str(tmp_path / "db"))
    base = 1_796_000_000_000
    db.append([{"ts_ms": base + i * 1000, "vehicle": f"v{i % 7}", "route": "R1" if i % 2 else "R2", "trip": "T1",
                "lat": 47.6, "lon": -122.3, "speed": 5.0, "bearing": 90.0, "delay": i % 400, "stop_seq": 3}
               for i in range(5000)])
    db.close()
    server, sdb, port = grpc_server.serve(str(tmp_path / "db"), port=0, block=False)
    try:
        sql = "SELECT route, count(*), max(delay) FROM positions WHERE delay > 100 GROUP BY route ORDER BY route"
        cols, rows, stats = grpc_server.query(f"127.0.0.1:{port}", sql, batch_rows=1)
        direct = sdb.query(sql)
        assert cols == direct.columns and rows == [tuple(r) for r in direct.rows] and len(rows) == 2
        assert stats["rows_scanned"] == 5000
        all_cols, all_rows, _ = grpc_server.query(f"127.0.0.1:{port}", "SELECT ts, vehicle FROM positions", batch_rows=777)
        assert len(all_rows) == 5000
        with pytest.raises(Exception):
            grpc_server.query(f"127.0.0.1:{port}", "SELECT nope FROM positions")
    finally:
        server.stop(0)
        sdb.close()


def test_feed_status_marks_stale():
    from types import SimpleNamespace

    from ghostbus.service import STALE_FEED_S, State

    st = SimpleNamespace(pipeline=SimpleNamespace(last_header_ts=1000), source="live")
    fresh = State.feed_status(st, wall=1000 + STALE_FEED_S - 1)
    stale = State.feed_status(st, wall=1000 + STALE_FEED_S + 1)
    assert not fresh["stale"] and stale["stale"] and stale["feed_age_s"] == STALE_FEED_S + 1
    st.source = "replay"  # replays run on feed time, never "stale"
    assert not State.feed_status(st, wall=10**10)["stale"]
    st.pipeline.last_header_ts, st.source = 0, "live"
    assert State.feed_status(st)["stale"]  # nothing received yet
