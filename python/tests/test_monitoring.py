"""Watching the live model: noticing a slip, blaming the right conditions, repairing it only when that helps, and what riders report."""
import importlib
import json
import math
import random
import sys

import numpy as np
import pytest

from world import ROOT

sys.path[:0] = [str(ROOT / "python"), str(ROOT / "scripts")]
from ghostbus import drift  # noqa: E402

import reports  # noqa: E402


def check(i, better=.25, model="m", **k):
    """One live check in which the site was `better` than the agency."""
    return {"t": 1_798_000_000 + i * 10800, "model": model, "scored": 1500, "trips": 320, "official_mae_min": 1.8, "ours_mae_min": 1.8 * (1 - better), "range_coverage_pct": 81.0, **k}


def test_a_lasting_loss_is_noticed_and_a_bad_check_is_not():
    rng = random.Random(3)
    fine = [check(i, 1 - math.exp(rng.gauss(drift.EXPECTED, .066))) for i in range(300)]
    assert not any(drift.state(fine[:n])["drift"] for n in range(1, 301)), "five weeks of ordinary ups and downs"
    assert not drift.state(fine + [check(300, .05)])["drift"], "one bad check"
    rows = fine + [check(300 + i, .09) for i in range(8)]                      # what losing the GPS inputs does
    first = next(n for n in range(301, 309) if drift.state(rows[:n])["drift"])
    s = drift.state(rows[:first])
    assert first - 300 <= 4 and rows[300]["t"] - 10800 * 3 <= s["since"] <= rows[300]["t"], "noticed within half a day, and it knows when it began"


def test_a_new_model_starts_with_a_clean_slate():
    bad = [check(i, .02) for i in range(6)]
    assert drift.state(bad)["drift"] and not drift.state(bad + [check(7, .27, model="new")])["drift"]
    assert drift.state([]) == {"model": None, "checks": 0, "shortfall": 0.0, "alarm_at": drift.ALARM, "since": None, "drift": False}
    assert drift.state([check(0, .02, trips=40)] * 9)["checks"] == 0, "nights with few buses are not evidence"


def test_accuracy_is_split_by_time_day_and_weather():
    rows = [check(0, .3, hour=8, weekday=1, wet=True), check(1, .1, hour=17, weekday=5, wet=False), check(2, .2, hour=23, weekday=6, wet=False), check(3, .2)]
    c = drift.by_condition(rows)
    assert c["Weather"]["Rain or snow"]["better_pct"] == 30 and c["Weather"]["Dry"]["better_pct"] == 15 and c["Weather"]["Dry"]["predictions"] == 3000
    assert set(c["Time of day"]) == {"Morning", "Afternoon", "Night"} and c["Day"]["Weekend"]["checks"] == 2
    assert [drift.part_of_day(h) for h in (0, 5, 6, 9, 10, 14, 15, 19, 20, 23)] == ["Night"] * 2 + ["Morning"] * 2 + ["Midday"] * 2 + ["Afternoon"] * 2 + ["Night"] * 2


def test_weak_lines_are_the_ones_where_we_do_not_help():
    weeks = {"2026-W52": {"7": [300, 30000, 20000, 240], "44": [150, 9000, 9900, 100]}, "2026-W53": {"44": [100, 6000, 6600, 70], "9": [10, 100, 900, 1]}}
    assert [r["route"] for r in drift.weak_routes(weeks)] == ["44"], "9 has too few predictions to say"


def test_riders_settle_what_gps_cannot():
    r = lambda i, trip, came, said, gps: {"id": f"{i:016x}", "at": i, "trip": trip, "day": "20261230", "came": came, "said": said, "gps_today": gps}
    told = [r(1, "a", False, "likely_ghost", False), r(2, "a", False, "likely_ghost", False), r(3, "b", True, "likely_ghost", False),   # one right, one that came with a dead GPS
            r(4, "c", True, "tracked", True), r(5, "d", True, "tracked", True), r(6, "d", False, "tracked", True)]                     # d: two people who disagree
    s = reports.score(told)
    assert (s["reports"], s["trips"], s["split"]) == (6, 3, 1)
    assert (s["we_said_no"]["right"], s["we_said_no"]["of"]) == (1, 2) and s["we_said_yes"]["right"] == 1 and s["never_on_gps_and_did_not_come"]["of"] == 2
    assert reports.merge(told[:4], told[2:]) == told and reports.score([])["we_said_no"] == {"right": 0, "of": 0}


# ---------------------------------------------------------------- the repair
@pytest.fixture(scope="module")
def refresh():
    pytest.importorskip("xgboost")
    return importlib.import_module("ghostbus.refresh")


def recording(refresh, m, seed, wrong=0.0, trips=250):
    """Made-up buses whose arrivals the live model predicts well, except for `wrong` minutes it knows nothing about."""
    rng = np.random.default_rng(seed)
    n = trips * 12
    X = np.full((n, len(refresh.FEATURES)), np.nan, np.float32)
    h = rng.uniform(1, 29, n)
    late = np.repeat(rng.normal(2, 3, trips), 12)
    for name, v in {"h_official": h, "official_delay": late, "next_delay": late, "obs_delay": late, "gps_delay": late, "stops_ahead": h, "dist_km": h / 4, "route_delay": late / 2, "net_delay": 1.0}.items():
        X[:, refresh.AT[name]] = v
    d = {"X": X, "trip": np.repeat(np.arange(trips), 12), "h": h, **{f"key.{k}": np.full(n, -1, np.int64) for k in ("err_line", "err_line_hour", "err_stop", "err_stop_ahead", "err_between", "late_there", "late_here")}}
    d["y"] = refresh.trees(m["point"], refresh.full(d, m["habits"])) + rng.laplace(0, 1.0, n) + wrong
    return d


def test_a_model_is_replaced_only_when_the_new_one_is_better(refresh, tmp_path):
    live = refresh.load_model()
    same = refresh.exam(live, refresh.grow(live, recording(refresh, live, 1), rounds=20), recording(refresh, live, 2))
    assert not same["keep_new"], f"nothing was wrong, yet it was replaced: {same}"
    new = refresh.grow(live, recording(refresh, live, 1, wrong=1.5), rounds=60)
    r = refresh.exam(live, new, recording(refresh, live, 2, wrong=1.5))
    assert r["better_ci"][0] > 10 and 74 <= r["new_in_range_pct"] <= 90 and r["keep_new"], r
    refresh.save(new, tmp_path / "m.npz", {**live["info"], "exported": "x"})
    again = refresh.load_model(tmp_path / "m.npz")                               # what is saved is what was judged
    d = recording(refresh, live, 3)
    assert np.allclose(np.stack(refresh.run_model(again, d)), np.stack(refresh.run_model(new, d)))


def test_a_recording_without_enough_feed_files_is_left_out(tmp_path):
    from ghostbus.nowcast_data import session
    assert session(tmp_path, tmp_path / "session_1.npz") == {"snapshots": 0, "rows": 0} and not (tmp_path / "session_1.npz").exists()


def test_too_few_recordings_change_nothing(refresh, tmp_path, capsys):
    refresh.main([str(tmp_path), "--out", str(tmp_path / "m.npz"), "--report", str(tmp_path / "r.json")])
    assert json.loads((tmp_path / "r.json").read_text())["keep_new"] is False and not (tmp_path / "m.npz").exists()
