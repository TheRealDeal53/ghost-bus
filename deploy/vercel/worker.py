"""Commute Watch: checks watched buses and sends the alerts. A private function that only the platform's queue can call.

  schedule (one per commute, ~35 min before the bus)  ->  topic "commutes"  ->  this
  this  ->  /api/commute/check  ->  a notification if something is wrong  ->  topic again, 4 minutes later, until the bus is due

What was already said today travels in the message, so nothing is stored. Each kind of problem is reported once a day at most.
A second schedule ("poll", every 15 min) keeps the site's memory of which trips have had a bus alive when nobody visits.
"""
import asyncio
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from vercel.queue import Message, send, subscribe

sys.path.insert(0, str(Path(__file__).resolve().parent / "api"))
import _commute as cw  # noqa: E402
from _obs import log  # noqa: E402

TOPIC, TZ = "commutes", ZoneInfo("America/Los_Angeles")
SITE = f"https://{os.environ.get('VERCEL_PROJECT_PRODUCTION_URL', 'ghost-bus-one.vercel.app')}"
clock = lambda t: datetime.fromtimestamp(t, TZ).strftime("%I:%M %p").lstrip("0")


def fetch(path: str, **q) -> dict:
    req = urllib.request.Request(f"{SITE}{path}?{urllib.parse.urlencode(q)}", headers={"User-Agent": "ghostbus-watch/1.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


def count(kind: str) -> None:
    """Totals per day, shown on the health page. Two alerts in the same instant can count as one; nothing depends on it."""
    try:
        from vercel.cache import get_cache
        c, k = get_cache(namespace="ghostbus"), f"alerts-{datetime.now(TZ):%Y%m%d}"
        n = c.get(k) or {}
        c.set(k, {**n, kind: n.get(kind, 0) + 1}, {"ttl": 8 * 86400})
    except Exception as e:
        log("warning", "count_failed", error=type(e).__name__)


def forget(name: str) -> None:
    from vercel.schedules.sync import ScheduleNotFoundError, delete_schedule
    try:
        delete_schedule(name, namespace=TOPIC)
    except ScheduleNotFoundError:
        pass


def wanted(name: str) -> bool:
    """Is this commute still watched? Someone may have turned alerts off after today's checks began."""
    from vercel.schedules.sync import ScheduleNotFoundError, get_schedule
    try:
        get_schedule(name, namespace=TOPIC)
        return True
    except ScheduleNotFoundError:
        return False


def look(m: dict, now: float, fetch=fetch, push=cw.push, count=count, forget=forget, wanted=wanted) -> tuple[dict, int] | None:
    """One check of one commute. Returns the message for the next check and the seconds to wait, or None when done."""
    c, told = m["payload"], m.get("told", [])
    if "sched" in m and now > m["sched"] + 1800:
        return None  # delivered far too late to be of any use
    d = fetch("/api/commute/check", stop_id=c["stop_id"], route=c["route"], at=c["at"])
    if d["state"] in ("no_service", "passed") or abs(d["sched"] - now) > 3 * 3600:
        return None  # a holiday, a changed timetable, or the bus has come
    if d["state"] in cw.ALERTS and now >= d["sched"] - cw.CHECK_BEFORE_S - 60 and not d["stale"] and d["state"] not in told:
        if not wanted(m["name"]):
            return None
        title, text = cw.message(d["state"], d, clock)
        r = push(c["sub"], title, text, f"/?{urllib.parse.urlencode({'route': c['route'], 'stop': c['stop_id']})}", f"{m['name'][-24:]}")
        count(d["state"] if r == "sent" else r)
        log("info" if r in ("sent", "gone") else "error", "alert", kind=d["state"], result=r, route=c["route"])
        if r == "gone":
            forget(m["name"])  # alerts were turned off in the browser
            return None
        if r == "sent":
            told = [*told, d["state"]]
    wait = cw.next_look(now, d["sched"])
    return None if wait is None else ({**m, "told": told, "sched": d["sched"], "n": m.get("n", 0) + 1}, int(wait))


@subscribe(topic=TOPIC, consumer_group="watch", retry_after=30, max_attempts=5)
async def on_message(message: Message[dict[str, object]]) -> None:
    m = message.payload
    if m["name"] == "poll":
        await asyncio.to_thread(fetch, "/api/health")
        return
    after = await asyncio.to_thread(look, m, time.time())
    if after is not None:
        again, wait = after
        await send(TOPIC, again, delay=wait, retention=wait + 3600, idempotency_key=f"{m['executionId']}-{again['n']}")
