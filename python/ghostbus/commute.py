"""Commute Watch: is the bus someone takes every day all right today?

`judge` is the whole decision, a pure function of one snapshot, so the live alerts, the page and the
replay that measures them (alerts_eval.py) all run the same rule:

  canceled   the agency canceled the trip
  missing    a likely ghost: still shown to riders, but on past days a trip in this situation mostly had no bus (noshow.py)
  not_left   its bus is still on an earlier trip or the agency expects a late start, LATE_S or more at this stop
  late       a GPS-tracked bus is predicted LATE_S or more behind the timetable at this stop
  early      a GPS-tracked bus is predicted EARLY_S or more ahead of it
  on_time    a GPS-tracked bus, neither of the above
  waiting    nothing to say yet: the trip has not started, or the feed does not list it
  passed     the bus has already been at this stop
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

for _n in ("httpx", "httpx2"):  # it logs every address it calls, and a commute's name there is the key that deletes it
    logging.getLogger(_n).setLevel(logging.WARNING)

LATE_S = 5 * 60
EARLY_S = 2 * 60
ALERTS = ("canceled", "missing", "not_left", "late", "early")
CHECK_BEFORE_S = 20 * 60  # the first look; then every CHECK_EVERY_S until the bus was due
CHECK_EVERY_S = 4 * 60


def judge(trip: dict | None, i: int, sched: float, eta: tuple | None, official: float | None = None) -> str:
    """trip: this commute's trip in the snapshot (or None); i: the stop's place in it;
    sched: timetable time at the stop; eta: our (expected, early, late) times there, if there is a prediction;
    official: the agency's time there."""
    if trip is None:
        return "waiting"
    if trip["status"] == "canceled":
        return "canceled"
    if trip["status"] == "likely_ghost":
        return "missing"
    if trip["status"] == "late_start" and official is not None and official - sched >= LATE_S:
        return "not_left"
    if trip["status"] == "ended" or (trip["b"] is not None and i < trip["b"].cur):
        return "passed"
    if trip["status"] != "tracked" or eta is None:
        return "waiting"
    d = eta[0] - sched
    return "late" if d >= LATE_S else "early" if d <= -EARLY_S and not trip["waiting"] else "on_time"


def message(state: str, d: dict, clock) -> tuple[str, str]:
    """(title, text) of the notification. d is /api/commute/check's answer; clock formats an epoch time."""
    n, at = d.get("next"), clock(d["sched"])
    then = f"The next confirmed bus arrives about {clock(n['eta'])}." if n else "No later bus is on GPS yet."
    title = f"{d['route']} · {d['stop']}"
    if state == "canceled":
        return title, f"Your {at} bus is canceled. {then}"
    if state == "missing":
        m = d.get("missed") or 0
        why = f"The bus that runs it also missed its last {m} trips." if m > 1 else "The bus that runs it did not show up for its previous trip." if m else "No bus has shown up on GPS."
        return title, f"Your {at} bus is probably not coming. {why} {then}"
    if state == "not_left":
        return title, f"Your {at} bus has not started its trip yet. The agency expects it about {clock(d['official'])}, {round((d['official'] - d['sched']) / 60)} min late. {then}"
    m = round(abs(d["eta"] - d["sched"]) / 60)
    if state == "late":
        return title, f"Your {at} bus is running {m} min late. Expect it about {clock(d['eta'])}."
    return title, f"Your {at} bus is running {m} min early. Be at the stop by {clock(min(d['early'], d['eta']))}."


# ---------------------------------------------------------------- when to look, and who may be told
WAKE_MIN = 35  # the schedule fires this long before the bus; the platform may start it up to 15 min later
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com", ".push.apple.com", ".notify.windows.com")


def cron(at: str, days: list[int]) -> str:
    """When to wake up for a bus at hh:mm on these days (0 = Sunday), as a crontab line in local time."""
    t = int(at[:2]) * 60 + int(at[3:]) - WAKE_MIN
    back = t < 0  # a bus just after midnight: wake up the evening before
    return f"{t % 60} {t % 1440 // 60} * * {','.join(str(x) for x in sorted({(d - back) % 7 for d in days}))}"


def next_look(now: float, sched: float) -> float | None:
    """Seconds until the next check of a bus due at sched, or None when there is nothing left to warn about."""
    first = sched - CHECK_BEFORE_S
    if now < first - 5:
        return first - now
    return CHECK_EVERY_S if now <= sched else None


def valid_subscription(sub: dict) -> bool:
    """A browser's push subscription, at a real push service: the server must never call an address of someone's choosing."""
    try:
        u = urlsplit(sub["endpoint"])
        host = u.hostname or ""
        ok = u.scheme == "https" and u.port in (None, 443) and not u.username and len(sub["endpoint"]) < 1500
        return ok and any(host == h or (h[0] == "." and host.endswith(h)) for h in PUSH_HOSTS) and \
            all(re.fullmatch(r"[A-Za-z0-9_-]{%d}" % n, sub[k]) is not None for k, n in (("p256dh", 87), ("auth", 22), ("vapid", 43)))
    except (KeyError, TypeError, ValueError):
        return False


def push(sub: dict, title: str, text: str, url: str, tag: str, ttl: int = 900) -> str:
    """Encrypt and send one notification: "sent", "gone" (the browser dropped the subscription) or "failed".

    sub["vapid"] is this browser's own signing key, made on the device when alerts were turned on. There is no key
    shared by every subscription, so no server secret exists to leak or lose."""
    import json

    from pywebpush import WebPushException, webpush
    try:
        webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                json.dumps({"title": title, "body": text, "url": url, "tag": tag}), vapid_private_key=sub["vapid"],
                vapid_claims={"sub": "https://ghost-bus-one.vercel.app"}, ttl=ttl, timeout=8, headers={"Urgency": "high"})
        return "sent"
    except WebPushException as e:
        return "gone" if e.response is not None and e.response.status_code in (403, 404, 410) else "failed"
    except Exception:
        return "failed"
