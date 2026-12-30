"""The prediction pipeline, one stage at a time: clock, one bus, the fleet, the model, the served answer.

The last test is the gate that matters: the shipped model must keep beating the official time on a day it never trained on."""
import datetime as dt
import json
import math
from pathlib import Path

import numpy as np
import pytest

from world import DAY, NOW, SITE  # noqa: F401  (puts the site's code on the path)

import _nowcast as nc  # noqa: E402
from _trees import predict  # noqa: E402

F = {n: i for i, n in enumerate(nc.FEATURES)}


def read(w, t, sched, now=NOW, late=0, seq=None, stopped=False, stops=None, at=None):
    """One bus as the feed would describe it, `at` metres along its route."""
    P = w.api.PACK
    cur = int(np.searchsorted(sched + late, now, "right"))
    s = float(np.interp(now - 20 - late, sched, t.dist)) if at is None else at
    x, y, *_, cum = P.shape(t.shape)
    lon, lat = np.interp(s, cum, x) / P.sx[0] * P.shape_lon[0], np.interp(s, cum, y) / P.sy[0] * P.shape_lat[0]
    stops = [(int(t.seq[i]), int(sched[i] + late)) for i in range(max(0, cur - 2), len(sched))] if stops is None else stops
    return nc.read_bus(P, t.trip_id, DAY, stops, lat, lon, now - 20, int(t.seq[min(cur, len(sched) - 1)]) if seq is None else seq, stopped, now)


@pytest.mark.parametrize("day,utc", [("20261214", "2026-12-14T08:00"), ("20260308", "2026-03-08T07:00"), ("20261101", "2026-11-01T08:00"), ("20260701", "2026-07-01T07:00")])
def test_service_day_starts_twelve_hours_before_noon(day, utc):
    """On the two days the clocks change this is not midnight, and getting it wrong makes every bus an hour late."""
    assert nc.origin(day) == int(dt.datetime.fromisoformat(utc + "+00:00").timestamp())


@pytest.mark.parametrize("late", [-120, 0, 90, 600, 1500])
def test_reads_how_late_a_bus_is(w, late):
    t, sched = w.pick(-2400, -1500, 20)
    b = read(w, t, sched, late=late)
    assert abs(b.obs_delay - late) <= 1 and abs(b.next_delay - late) <= 1, "from the stops it passed and the next one"
    assert abs(b.gps_delay - late) < 45 and b.off_route < 30, "and independently from its position"
    assert abs(nc.current_delay(b) - late) <= 1 and not b.at_terminal
    assert len(b.future) and (b.eta[b.future] > NOW).all()


def test_a_layover_is_never_early(w):
    t, sched = w.pick(300, 900)
    b = read(w, t, sched, seq=int(t.seq[0]), stopped=True, at=0.0, stops=[(int(t.seq[0]), NOW - 1500)] + [(int(q), int(a)) for q, a in zip(t.seq[1:], sched[1:])])
    assert b.at_terminal and nc.current_delay(b) == 0 and not math.isfinite(b.obs_delay)


def test_what_cannot_be_read_is_not_guessed(w):
    t, sched = w.pick(-2400, -1500)
    P = w.api.PACK
    assert nc.read_bus(P, "no-such-trip", DAY, [], 47.6, -122.3, NOW, 1, False, NOW) is None
    assert nc.read_bus(P, t.trip_id, None, [], 47.6, -122.3, NOW, 1, False, NOW) is None
    b = read(w, t, sched, stops=[])
    assert len(b.future) == 0 and nc.features(b, nc.context([b]))[1].shape == (0, len(nc.FEATURES))
    assert not nc.plausible(0, 0) and not nc.plausible(math.nan, math.nan) and nc.plausible(47.6, -122.3)


def test_features_mean_what_their_names_say(w):
    t, sched = w.pick(-2400, -1500, 20)
    b = read(w, t, sched, late=300)
    k, X = nc.features(b, nc.context([b]))
    col = lambda n: X[:, F[n]]
    assert X.shape == (len(k), len(nc.FEATURES)) and X.dtype == np.float32 and not np.isinf(X).any()
    assert np.allclose(col("h_official"), (b.eta[k] - NOW) / 60, atol=1e-3) and (col("h_official") <= 30).all()
    assert np.allclose(col("official_delay"), 5, atol=.02) and np.allclose(col("obs_delay"), 5, atol=.02)
    assert (np.diff(col("dist_km")) >= 0).all() and (np.diff(col("stops_ahead")) > 0).all()


def test_the_bus_ahead_is_the_right_one(w):
    """The nearest other bus further along the same route and direction, never the bus itself or one behind it."""
    t, sched = w.pick(-2400, -1500, 20)
    b = read(w, t, sched, late=120)
    ctx = nc.context([b])
    ctx["route"][(t.route, t.dir)] = [(b.s - 900, 999.0, "behind"), (b.s, 120.0, t.trip_id), (b.s + 1500, 420.0, "ahead"), (b.s + 4000, 60.0, "far")]
    _, X = nc.features(b, ctx)
    assert np.allclose(X[:, F["lead_delay"]], 7) and np.allclose(X[:, F["lead_gap_km"]], 1.5, atol=1e-3) and np.allclose(X[:, F["lead_minus_own"]], 5, atol=.02)


def test_trees_follow_the_learned_branch_when_a_value_is_missing():
    m = {"left": np.array([1, -1, -1], np.int32), "right": np.array([2, -1, -1], np.int32), "root": np.array([0], np.int32), "feat": np.array([0, 0, 0], np.int16),
         "cond": np.array([5, 1, 2], np.float32), "dleft": np.array([True, False, False]), "base": np.float64(10)}
    assert predict(m, np.array([[4.9], [5.0], [np.nan]])).tolist() == [11, 12, 11]
    assert predict({**m, "dleft": np.array([False] * 3)}, np.array([[np.nan]])).tolist() == [12]


def test_served_predictions_from_feed_bytes_to_json(w):
    """The whole path. Whatever the model says, times must be in order along the route, in the future, and inside their own range."""
    trips = {}
    for late in (0, 200, 700):
        t, sched = w.pick(-1200, -600, 25)
        w.add(t, sched, late=late)
        trips[t.trip_id] = late
    s = w.api.snapshot()
    for tid, late in trips.items():
        t = s["by_trip"][tid]
        p, official = w.api.predicted(s, t), w.api.by_stop(t)
        ix = sorted(p)
        ours, early, latest = np.array([p[i] for i in ix]).T
        assert len(ix) > 3 and all((np.diff(c) >= 0).all() for c in (ours, early, latest)), "never at a later stop before an earlier one"
        assert (early <= ours).all() and (ours <= latest).all() and (early >= NOW - 30).all()
        assert max(abs(o - official[i]) for o, i in zip(ours, ix)) < 900
        i = ix[len(ix) // 2]
        a = next(a for a in w.get(f"/api/arrivals?stop_id={w.api.PACK.meta['stops'][int(t['sched'].stop[i])]}")["arrivals"] if a["trip"] == tid)
        assert (a["ours"], a["early"], a["late"]) == p[i] and a["status"] == "tracked" and abs(a["delay_min"] - round(late / 60)) <= 1
    d = w.get("/api/predictions")
    assert {x[0] for x in d["predictions"]} == set(trips)


def test_the_model_still_beats_the_official_time_on_buses_it_never_saw():
    """208 real trips from after 22:47 on 29 Dec 2026, when the model's training data ends. None of them was in it. One prediction per
    trip and distance, with when the bus really came."""
    z = np.load(Path(__file__).parent / "fixtures" / "unseen_day.npz")
    m = np.load(SITE / "data" / "nowcast.npz")
    assert max(json.loads(str(m["info"]))["trained_on"]) == "20261229" and z["t0"].min() > 1798613199, "the buses are no longer unseen: replace them with newer ones"
    part = lambda n: {k.split(".")[1]: m[k] for k in m.files if k.startswith(n + ".")}
    X, y, h = z["X"], z["late_min"], z["minutes_ahead"]
    c = predict(part("point"), X)
    ours, official = np.abs(y - c), np.abs(y)
    assert ours.mean() < 1.25 and ours.mean() < official.mean() * .85, (ours.mean(), official.mean())
    for a, b in ((0, 5), (5, 10), (10, 20)):
        q = (h > a) & (h <= b)
        assert ours[q].mean() < official[q].mean() * .92, (a, b, ours[q].mean(), official[q].mean())
    w = m["widen"][np.clip(np.searchsorted([0, 2, 5, 10, 15, 20, 30.01], h, "right") - 1, 0, 5)]
    inside = (y >= np.minimum(predict(part("q10"), X) - w, c)) & (y <= np.maximum(predict(part("q90"), X) + w, c))
    assert .72 < inside.mean() < .92, f"ranges hold {inside.mean():.0%} of arrivals; they promise 80%"
