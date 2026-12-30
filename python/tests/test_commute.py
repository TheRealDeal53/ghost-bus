"""Commute Watch: what counts as a problem, when to look, who is told, and what is stored."""
import base64
import json
import os
import sys
import types
from pathlib import Path

import pytest

from world import DAY, NOW, SITE

sys.path.insert(0, str(SITE))
import _commute as cw  # noqa: E402  (the copy the site runs)

pytest.importorskip("vercel.queue")
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def browser():
    """A push subscription as a browser makes it, and the private keys that let the test read what it receives."""
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    ua, sign, auth = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()), os.urandom(16)
    pub = ua.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    return {"endpoint": "https://updates.push.services.mozilla.com/wpush/v2/abc", "p256dh": b64(pub), "auth": b64(auth),
            "vapid": b64(sign.private_numbers().private_value.to_bytes(32, "big"))}, ua, auth


@pytest.mark.parametrize("status,delta,want", [("tracked", 0, "on_time"), ("tracked", 299, "on_time"), ("tracked", 300, "late"), ("tracked", -119, "on_time"),
                                               ("tracked", -120, "early"), ("likely_ghost", None, "missing"), ("canceled", None, "canceled"), ("no_gps", None, "waiting"),
                                               ("upcoming", None, "waiting"), ("ended", None, "passed")])
def test_what_counts_as_a_problem(status, delta, want):
    t = {"status": status, "b": None, "waiting": False}
    assert cw.judge(t, 5, 1000, None if delta is None else (1000 + delta, 0, 0)) == want


def test_judge_edges():
    t = lambda **k: {"status": "tracked", "b": None, "waiting": False, **k}
    assert cw.judge(None, 5, 1000, None) == "waiting"
    assert cw.judge(t(waiting=True), 5, 1000, (800, 0, 0)) == "on_time"  # standing at its first stop: it will not leave early
    assert cw.judge(t(b=types.SimpleNamespace(cur=6)), 5, 1000, (1000, 0, 0)) == "passed"
    assert cw.judge(t(status="late_start"), 5, 1000, None, 1400) == "not_left" and cw.judge(t(status="late_start"), 5, 1000, None, 1100) == "waiting"


def test_every_message_reads_as_a_sentence():
    d = {"route": "44", "stop": "UW Station", "sched": 100 * 60, "eta": 108 * 60, "early": 106 * 60, "official": 110 * 60, "next": {"eta": 109 * 60}}
    clock = lambda t: f"8:{int(t / 60) - 68:02d} AM"
    assert cw.message("missing", d, clock) == ("44 · UW Station", "Your 8:32 AM bus is probably not coming. No bus has shown up on GPS. The next confirmed bus arrives about 8:41 AM.")
    assert "did not show up for its previous trip" in cw.message("missing", {**d, "missed": 1}, clock)[1] and "missed its last 3 trips" in cw.message("missing", {**d, "missed": 3}, clock)[1]
    assert "running 8 min late. Expect it about 8:40 AM" in cw.message("late", d, clock)[1]
    assert "Be at the stop by 8:27 AM" in cw.message("early", {**d, "eta": 97 * 60, "early": 95 * 60}, clock)[1]
    assert "10 min late" in cw.message("not_left", d, clock)[1] and "No later bus" in cw.message("canceled", {**d, "next": None}, clock)[1]


def test_wake_up_time():
    assert cw.cron("08:32", [1, 2, 3, 4, 5]) == "57 7 * * 1,2,3,4,5"
    assert cw.cron("00:10", [0, 6]) == "35 23 * * 5,6"  # Sunday 00:10 is Saturday evening
    assert cw.next_look(0, 2100) == 900 and cw.next_look(900, 2100) == 240 and cw.next_look(2100, 2100) == 240 and cw.next_look(2101, 2100) is None


def test_only_real_push_services_are_called():
    sub, *_ = browser()
    assert cw.valid_subscription(sub)
    for e in ("http://updates.push.services.mozilla.com/x", "https://169.254.169.254/x", "https://fcm.googleapis.com.evil.com/x", "https://evil.com/fcm.googleapis.com",
              "https://user@fcm.googleapis.com/x", "https://fcm.googleapis.com:8080/x", "https://notify.windows.com.evil.org/", "file:///etc/passwd", "https://[::1", ""):
        assert not cw.valid_subscription({**sub, "endpoint": e}), e
    for k in ("p256dh", "auth", "vapid"):
        assert not cw.valid_subscription({**sub, k: sub[k][:-1] + "\n"}) and not cw.valid_subscription({x: y for x, y in sub.items() if x != k})


def test_the_browser_can_read_the_notification_and_nobody_else(monkeypatch):
    http_ece = pytest.importorskip("http_ece")
    import requests
    sub, ua, auth = browser()
    got = {}
    monkeypatch.setattr(requests, "post", lambda url, data=None, headers=None, **k: got.update(url=url, data=data, headers=headers) or types.SimpleNamespace(status_code=201, text="", reason="", headers={}))
    assert cw.push(sub, "44 · UW Station", "Your bus is late.", "/?route=44", "t") == "sent"
    assert got["url"] == sub["endpoint"] and b"late" not in got["data"]
    assert json.loads(http_ece.decrypt(got["data"], private_key=ua, auth_secret=auth, version="aes128gcm")) == {"title": "44 · UW Station", "body": "Your bus is late.", "url": "/?route=44", "tag": "t"}
    assert "vapid" in {k.lower(): v for k, v in got["headers"].items()}["authorization"]
    for code, want in ((410, "gone"), (404, "gone"), (500, "failed")):
        monkeypatch.setattr(requests, "post", lambda *a, _c=code, **k: types.SimpleNamespace(status_code=_c, text="", reason="", headers={}))
        assert cw.push(sub, "a", "b", "/", "t") == want


# ---------------------------------------------------------------- the endpoints
class Schedules:
    SchedulesError = type("SchedulesError", (Exception,), {})
    ScheduleNotFoundError = type("ScheduleNotFoundError", (SchedulesError,), {})

    def __init__(self):
        self.d = {}

    def query_schedules(self, namespace, page_size):
        return iter([types.SimpleNamespace(name=n) for n in self.d])

    def create_schedule(self, name, **k):
        self.d[name] = k

    def delete_schedule(self, name, namespace):
        if self.d.pop(name, None) is None:
            raise self.ScheduleNotFoundError


def test_watch_and_unwatch(w, monkeypatch):
    vs, sent = Schedules(), []
    monkeypatch.setattr(w.api, "schedules", lambda: vs)
    monkeypatch.setattr(w.api.cw, "push", lambda *a: sent.append(a) or "sent")
    t, sched = today(w, 3600, 5000)
    stop, at = w.api.PACK.meta["stops"][t.stop[4]], w.api.dt.datetime.fromtimestamp(sched[4], w.api.nc.TZ).strftime("%H:%M")
    body = {"stop_id": stop, "route": t.route_name, "at": at, "days": [1, 2, 3, 4, 5], "subscription": browser()[0]}
    post = lambda **k: w.http.post("/api/commute/watch", json={**body, **k})
    r = post()
    assert r.status_code == 200, r.text
    (name, s), = vs.d.items()
    assert r.json() == {"id": name} and s["topic"] == "commutes" and s["cron"].endswith("1,2,3,4,5") and s["timezone"] == "America/Los_Angeles"
    assert set(s["payload"]) == {"stop_id", "route", "at", "sub"} and len(json.dumps(s["payload"])) < 16_000 and len(sent) == 1
    assert post(at="03:33").status_code == 400  # no such bus
    assert post(subscription={**body["subscription"], "endpoint": "https://example.com/x"}).status_code == 400
    assert post(days=[7]).status_code == 422 and post(stop_id="nope").status_code == 404 and post(route="nope").status_code == 404
    monkeypatch.setattr(w.api.cw, "push", lambda *a: "gone")
    assert post().status_code == 502 and len(vs.d) == 1  # nothing is kept for a browser that cannot be reached
    monkeypatch.setattr(w.api.cw, "push", lambda *a: "sent")
    for _ in range(9):
        assert post().status_code == 200
    assert post().status_code == 400  # ten a device
    assert w.http.post("/api/commute/unwatch", json={"id": name}).status_code == 200 and name not in vs.d
    assert w.http.post("/api/commute/unwatch", json={"id": name}).status_code == 200  # already gone is fine
    assert w.http.post("/api/commute/unwatch", json={"id": "../x"}).status_code == 422
    vs.query_schedules = lambda **k: (_ for _ in ()).throw(vs.SchedulesError())
    assert post().status_code == 503


def today(w, *a):
    """A trip that runs on the test's day (the calendar matters here)."""
    while True:
        t, sched = w.pick(*a)
        if w.api.PACK.services(DAY)[w.api.PACK.trip_svc[w.api.PACK.ix[t.trip_id]]]:
            return t, sched


def check(w, t, i, sched):
    at = w.api.dt.datetime.fromtimestamp(sched[i], w.api.nc.TZ).strftime("%H:%M")
    return w.get(f"/api/commute/check?stop_id={w.api.PACK.meta['stops'][t.stop[i]]}&route={t.route_name}&at={at}")


def test_check_follows_the_bus(w):
    ghost, late, early = (today(w, -1500, -1000) for _ in range(3))
    w.add(*ghost, bus=False, assigned=False)
    from world import nobody_came
    nobody_came(w, ghost[0])
    w.add(*late, late=600)
    w.add(*early, late=-300)
    at = lambda s: int(w.api.np.searchsorted(s, NOW + 500))
    got = {k: check(w, x[0], at(x[1]), x[1]) for k, x in (("ghost", ghost), ("late", late), ("early", early))}
    assert [(got[k]["state"], got[k]["trip"]) for k in got] == [("missing", ghost[0].trip_id), ("late", late[0].trip_id), ("early", early[0].trip_id)]
    assert w.get("/api/commute/check?stop_id=575&route=7&at=03:33")["state"] == "no_service"
    assert w.http.get("/api/commute/check?stop_id=575&route=7&at=25:00").status_code == 422


def test_times_are_the_timetable(w):
    t = w.get("/api/commute/times?stop_id=575&route=7")["times"]
    assert set(t) == {"weekday", "saturday", "sunday"} and len(t["weekday"]) > 50 and all(x == sorted(set(x)) for x in t.values())
    assert all(w.get(f"/api/commute/check?stop_id=575&route=7&at={x}")["state"] != "no_service" for x in t["weekday"][:: 9])
    assert any(x < "02:00" for x in t["weekday"])  # last night's service day runs past midnight


# ---------------------------------------------------------------- the checker
@pytest.fixture
def watch():
    import importlib
    return importlib.import_module("worker")


def run(watch, states, push=lambda *a: "sent", start=-1500, wanted=lambda n: True):
    """Play one morning: the bus is due at 0, the schedule fires at `start`, the site answers states(now)."""
    m, now, sent, counts, gone = {"name": "a" * 16 + "-" + "b" * 24, "executionId": "e", "payload": {"stop_id": "1", "route": "44", "at": "08:32", "sub": {}}}, start, [], [], []
    base = 1_797_280_200
    for _ in range(50):
        d = {"state": states(now), "sched": base, "stale": False, "route": "44", "stop": "UW", "eta": base + 480, "early": base + 400, "official": base + 600}
        r = watch.look(m, base + now, fetch=lambda *a, **k: d, push=lambda *a: sent.append((now, a[2])) or push(*a), count=counts.append, forget=gone.append, wanted=wanted)
        if r is None:
            return sent, counts, gone, now
        m, wait = json.loads(json.dumps(r[0])), r[1]
        now += wait
    raise AssertionError("never stops")


def test_quiet_when_fine_and_stops_after_the_bus(watch):
    sent, counts, _, end = run(watch, lambda t: "on_time" if t < 0 else "passed")
    assert not sent and not counts and 0 <= end <= 240


def test_each_problem_is_told_once(watch):
    sent, counts, *_ = run(watch, lambda t: "waiting" if t < -700 else "missing" if t < -300 else "late")
    assert [("probably not coming" in x, "min late" in x) for _, x in sent] == [(True, False), (False, True)] and counts == ["missing", "late"]


def test_not_before_the_bus_is_near(watch):
    sent, *_ = run(watch, lambda t: "late", start=-2100)
    assert len(sent) == 1 and -1261 <= sent[0][0] <= -1190


def test_a_browser_that_turned_alerts_off_is_forgotten(watch):
    sent, counts, gone, _ = run(watch, lambda t: "late", push=lambda *a: "gone")
    assert len(sent) == 1 and gone == ["a" * 16 + "-" + "b" * 24]


def test_a_failed_push_is_tried_again_at_the_next_look(watch):
    n = iter(["failed", "sent"])
    sent, counts, *_ = run(watch, lambda t: "late", push=lambda *a: next(n))
    assert len(sent) == 2 and counts == ["failed", "late"]


def test_no_alert_after_it_was_turned_off(watch):
    """Today's checks may already be under way when someone removes the commute."""
    sent, counts, *_ = run(watch, lambda t: "late", wanted=lambda n: False)
    assert not sent and not counts
