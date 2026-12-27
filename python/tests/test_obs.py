"""Logs and error tracking: every failure leaves one searchable line and one count, and nothing personal."""
import json

import pytest

from world import NOW  # noqa: F401
import _obs as obs  # noqa: E402


def lines(capsys):
    return [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]


def test_a_crash_is_logged_counted_and_explained_to_the_rider(w, capsys, monkeypatch):
    monkeypatch.setattr(w.api, "snapshot", lambda *a: {}["secret stop"])
    r = w.http.get("/api/arrivals?stop_id=575&route=7")
    assert r.status_code == 500 and "KeyError" not in r.text and r.json()["request"] == r.headers["x-request-id"]
    crash, req = (next(x for x in l if x["event"] == e) for l in [lines(capsys)] for e in ("unhandled", "request"))
    assert crash["error"] == "KeyError" and crash["where"].startswith("test_obs.py:") and crash["request"] == req["request"] == r.json()["request"]
    assert crash["path"] == req["path"] == "/api/arrivals", "logs hold the route template, not what the rider asked for"
    assert set(req) == {"t", "level", "event", "request", "path", "status", "ms"}, "and nothing else that came from the rider"
    w.http.get("/api/arrivals?stop_id=575&route=7")
    g = next(iter(w.get("/api/errors")["days"].values()))["server"]
    assert [(x["n"], x["group"]) for x in g] == [(2, crash["group"])] and "secret" not in json.dumps(g)


def test_a_failing_agency_is_a_warning_with_the_age_of_the_data(w, capsys):
    w.add(*w.pick(-1200, -900))
    w.get("/api/summary")
    w.fail = "timeout"
    w.advance(60, feed=False)
    w.get("/api/summary")
    e = next(x for x in lines(capsys) if x["event"] == "feed_refresh_failed")
    assert e["level"] == "warning" and e["error"] == "TimeoutError" and e["last_good_age_s"] == 60


def test_browser_errors_are_limited_and_their_text_is_not_public(w, capsys):
    post = lambda m="x is not a function": w.http.post("/api/client-error", json={"message": m, "where": "/app.js:10"}).status_code
    assert post("a" * 301) == 422
    assert {post() for _ in range(50)} == {204}
    assert sum(x["event"] == "browser" for x in lines(capsys)) == 30
    day = next(iter(w.get("/api/errors")["days"].values()))
    assert day["browser"] == 30 and "not a function" not in json.dumps(day)
    w.advance(61)
    post()
    assert sum(x["event"] == "browser" for x in lines(capsys)) == 1


class Shared(dict):
    down = False
    __bool__ = lambda self: True   # an empty cache is still a cache

    def get(self, k):
        if self.down:
            raise OSError
        return super().get(k)

    def set(self, k, v, o):
        self[k] = json.loads(json.dumps(v))


def test_instances_add_up_and_a_broken_cache_loses_nothing(capsys):
    box, t = Shared(), [float(NOW)]
    a, b = (obs.Errors(cache=lambda: box, clock=lambda: t[0]) for _ in range(2))
    for e in (a, b, a):
        e.add("server", "KeyError in /api/trip", "index.py:1")
    a.report(), b.report()
    assert next(iter(a.report().values()))["server"][0]["n"] == 3
    box.down = True
    a.add("server", "KeyError in /api/trip", "index.py:1")
    a.report()
    box.down = False
    assert next(iter(a.report().values()))["server"][0]["n"] == 4
    for i in range(100):
        a.add("server", f"kind {i}", "x")
    assert len(next(iter(a.report().values()))["server"]) <= obs.KEEP


def test_a_log_line_is_always_one_line_of_json(capsys):
    obs.log("info", "x", text="two\nlines “ü”", missing=None, odd={1, })
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and json.loads(out)["text"] == "two\nlines “ü”" and "missing" not in out
