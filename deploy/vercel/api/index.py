"""Ghost Bus Live: serverless API (Vercel Python, FastAPI).

Reads King County Metro's public GTFS-realtime feeds on demand, classifies every trip the
official feed is predicting, and predicts each arrival with a calibrated range:

  tracked       a bus is reporting GPS on this trip (waiting = still at its first stop)
  upcoming      not due to start yet, or only just
  overdue       should have started, no sign of a bus, and still a fair chance that one comes
  late_start    its bus is still finishing an earlier trip, or the agency itself expects it 10+ min late
  no_gps        there is a bus (one is assigned, or it reported earlier today), but its GPS has gone quiet
  likely_ghost  probably not coming: no bus reports, none is assigned, and on past days trips in this situation mostly had
                none (_noshow.py). Often known before the trip is due, because the same bus already missed earlier trips
  untracked     a line that often runs without GPS, so no position says nothing
  ended         finished: no predicted stop is left, or its bus is already on its next trip
  canceled      the agency marked it CANCELED

How often a likely ghost really is one is measured by python/ghostbus/noshow_train.py and alerts_eval.py.

Feeds are cached 20 s per instance and responses carry CDN cache headers, so the agency is
polled a few times a minute at most, whatever the traffic. If the agency fails, the last good
snapshot is served for up to 10 minutes, marked stale, and arrival predictions are withheld
once it is too old to trust. /api/query runs GhostQL on archived positions in the C++ engine.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import secrets
import sys
import tarfile
import threading
import time
import traceback
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

import numpy as np
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # the vendored modules next to this file
import _commute as cw  # noqa: E402
import _helper as helper  # noqa: E402
import _looks as looks  # noqa: E402
import _mcp_http as mcp_http  # noqa: E402
import _noshow as ns  # noqa: E402
import _nowcast as nc  # noqa: E402
import _obs as obs  # noqa: E402
from _schedpack import Pack  # noqa: E402
from _trees import predict  # noqa: E402

VP_URL = os.environ.get("VP_URL", "https://s3.amazonaws.com/kcm-alerts-realtime-prod/vehiclepositions.pb")
TU_URL = os.environ.get("TU_URL", "https://s3.amazonaws.com/kcm-alerts-realtime-prod/tripupdates.pb")
FEED_TTL_S = float(os.environ.get("FEED_TTL_S", 20))
SERVE_WHILE_REFRESHING_S = 45  # others are answered from the last snapshot up to this old while one request fetches a new one
SLOW_REQUEST_S = 3      # requests slower than this are logged
SLOW_REFRESH_MS = 5000   # health reports trouble above this
STALE_FEED_S = 90       # shown as stale
UNUSABLE_FEED_S = 600   # an outage longer than this returns 503 instead of old data
OVERDUE_S, SILENT_S = 300, 600  # after the start: from when a trip without a bus is overdue; from when its assigned bus should have reported
AGENCY_LATE_S = 600     # the agency already expects it this late: a late start, not a ghost
NEARLY_OVER_S = 300     # this close to its scheduled end the agency is about to drop it anyway
BUSY_ELSEWHERE_S = 600
MAX_GPS_AGE_S = 300     # do not predict from a bus that has gone quiet
BANDS = np.array([0, 2, 5, 10, 15, 20, 30.01])

PACK = Pack(ROOT / "data" / "schedpack.npz")
NAMES = PACK.meta["stop_names"]
TRIP_IDS = list(PACK.ix)
ROUTE_NAME = dict(zip(PACK.meta["routes"], PACK.meta["route_names"]))


def _load_model():
    z = np.load(ROOT / "data" / "nowcast.npz")
    if list(z["features"]) != nc.FEATURES + nc.HABITS:
        raise RuntimeError("model and feature code disagree")
    m = {"widen": z["widen"], "info": json.loads(str(z["info"])), "habits": nc.Habits.load(z)}
    for k in z.files:
        if "." in k and not k.startswith("habit."):
            a, b = k.split(".")
            m.setdefault(a, {})[b] = z[k]
    return m


MODEL = _load_model()
NOSHOW, RUNS = ns.Model(ROOT / "data" / "noshow.npz", predict), ns.Runs(PACK)
ARCHIVE = ROOT / "data" / "ghostdb.tar"  # past positions for /api/query; not in git, so a copy built from a clone has none
app = FastAPI(title="Ghost Bus Live")

# ---------------------------------------------------------------- metrics (Prometheus text format)
INSTANCE, STARTED = uuid.uuid4().hex[:8], time.time()
BUCKETS = (.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10)
_mlock = threading.Lock()
_count: dict[tuple, float] = {}
_hist: dict[str, list] = {}


def inc(name: str, v: float = 1, **labels):
    k = (name, tuple(sorted(labels.items())))
    with _mlock:
        _count[k] = _count.get(k, 0) + v


@app.middleware("http")
async def observe(request: Request, call_next):
    t = time.perf_counter()
    code, rid = 500, (request.headers.get("x-vercel-id") or uuid.uuid4().hex)[-24:]
    if os.environ.get("VERCEL"):
        from vercel.headers import set_headers
        set_headers(request.headers)  # carries this deployment's own short-lived identity to the platform's APIs
    try:
        r = await call_next(request)
        code = r.status_code
        r.headers["X-Request-Id"] = rid
        return r
    except Exception as e:  # a bug: the rider gets a plain message and an id, the log gets the rest
        path = getattr(request.scope.get("route"), "path", "other")
        obs.log("error", "unhandled", request=rid, path=path, error=type(e).__name__, message=str(e)[:300], where=obs.where(e),
                group=ERRORS.add("server", f"{type(e).__name__} in {path}", obs.where(e)), trace=traceback.format_exc()[-3000:])
        return JSONResponse({"detail": "Something went wrong on our side. Try again in a moment.", "request": rid}, 500, headers={"Cache-Control": "no-store", "X-Request-Id": rid})
    finally:
        dt = time.perf_counter() - t
        route = request.scope.get("route")
        path = getattr(route, "path", "other")  # the template, never the raw URL: bounded labels, nothing personal
        inc("ghostbus_http_requests_total", path=path, code=str(code))
        with _mlock:
            h = _hist.setdefault(path, [0] * (len(BUCKETS) + 1) + [0.0])
            h[next((i for i, b in enumerate(BUCKETS) if dt <= b), len(BUCKETS))] += 1
            h[-1] += dt
        if code >= 500 or dt > SLOW_REQUEST_S:
            obs.log("error" if code >= 500 else "warning", "request", request=rid, path=path, status=code, ms=round(dt * 1000))


def cached(payload, s_maxage: int = 20) -> JSONResponse:
    return JSONResponse(payload, headers={"Cache-Control": f"public, s-maxage={s_maxage}, stale-while-revalidate=40"})


# ---------------------------------------------------------------- live state
_lock = threading.Lock()
_POOL = ThreadPoolExecutor(2)
_feed: dict = {"at": 0.0}
_last_report: dict[str, int] = {}


def _fetch(url: str) -> bytes:
    for attempt in (0, 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "transit-reliability/2.0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                return r.read()
        except Exception:
            inc("ghostbus_feed_fetch_errors_total")
            if attempt:
                raise
            time.sleep(0.3)


MEMORY = looks.Memory()  # which trips have had a bus today; worker.py keeps it going when nobody visits
_shared = {"slot": -1, "tried": 0.0, "ok": False}


def _cache():
    if not os.environ.get("VERCEL"):
        return None  # one process: its own memory is enough
    from vercel.cache import get_cache
    return get_cache(namespace="ghostbus")


ERRORS = obs.Errors(cache=lambda: _cache())


def remember(now: int, veh: dict) -> None:
    """Note what this look at the network shows. Once per 5-minute slot, take in what the other instances and the worker saw."""
    seen = looks.on_trips(veh.values())
    MEMORY.add(now, seen, len(veh))
    t = time.time()
    if looks.slot(t) == _shared["slot"] or t - _shared["tried"] < 60:
        return
    _shared["tried"] = t
    try:
        if c := _cache():
            if looks.catch_up(c, MEMORY, t):
                _shared["slot"] = looks.slot(t)
            elif t % looks.SLOT_S > 120:  # the worker should have looked by now
                looks.put(c, t, now, seen, len(veh))
                _shared["slot"] = looks.slot(t)
        else:
            MEMORY.forget(t)
        _shared["ok"] = bool(c)
    except Exception as e:  # a missing memory makes the ghost list shorter, never the site unavailable
        inc("ghostbus_shared_memory_errors_total", reason=type(e).__name__)
        obs.log("warning", "shared_memory_failed", error=type(e).__name__)


def trip_status(u: dict, s, b_on, now: int, veh: dict, active: dict, start: int | None, end: int | None, risk: float | None = None) -> str:
    """risk: the chance that no bus comes, when the no-show model has something to say about this trip."""
    if u["canceled"]:
        return "canceled"
    if b_on is not None:
        return "tracked"
    ahead = [(q, a) for q, a in u["stops"] if a > now]
    if start is not None and not NOSHOW.tracked(u["route"]):
        return "untracked" if ahead else "ended"
    if risk is not None and risk >= NOSHOW.bar:
        return "likely_ghost"  # often before it is due
    if start is None or now < start:
        return "upcoming"
    if not ahead or any(st > s.start for st in active.get(int(PACK.trip_block[PACK.ix[s.trip_id]]), ())):
        return "ended"  # nothing left to wait for, or the same bus is already on a later trip
    asg = veh.get(u["vehicle"]) if u["vehicle"] else None
    if asg is not None and asg["trip"] and asg["trip"] != u["trip"] and now - asg["ts"] < BUSY_ELSEWHERE_S:
        return "late_start"
    if s.trip_id in MEMORY.seen.get(u["start_date"], ()):
        return "no_gps"
    if now < start + OVERDUE_S:
        return "upcoming"
    if u["vehicle"]:
        return "no_gps" if now >= start + SILENT_S else "upcoming"
    q, a = min(ahead)
    i = int(np.searchsorted(s.seq, q))
    if i < len(s.seq) and a - (start + s.off[i]) >= AGENCY_LATE_S:
        return "late_start"
    return "overdue" if now <= end - NEARLY_OVER_S else "ended"


def _refresh() -> dict:
    t = time.perf_counter()
    vp = _POOL.submit(_fetch, VP_URL)  # both files at once
    tu = _fetch(TU_URL)
    raw = vp.result(), tu
    fetched = time.perf_counter()
    vt, tt, veh, ups = nc.parse(*raw)
    if not vt or not tt:
        raise ValueError("feed has no timestamp")
    if vt < _feed.get("feed_ts", 0):
        inc("ghostbus_feed_out_of_order_total")  # an older file from a cache: never step back in time
        raise ValueError("feed went backwards")
    dup = sum(_last_report.get(k) == v["ts"] for k, v in veh.items())
    inc("ghostbus_position_reports_total", len(veh))
    inc("ghostbus_position_duplicates_total", dup)
    _last_report.update({k: v["ts"] for k, v in veh.items()})
    now = tt  # the clock the model was trained on
    buses = nc.buses_in(PACK, now, veh, ups)
    on = {(v["trip"], v["start_date"]): v for v in veh.values() if v["trip"]}
    remember(now, veh)
    risk = NOSHOW.judge(PACK, RUNS, nc.origin, now, veh, ups, MEMORY)
    active: dict[int, list] = {}  # block (the trips one bus runs in a day) -> start times of its trips that have a bus now
    for v in veh.values():
        k = PACK.ix.get(v["trip"])
        if k is not None and now - v["ts"] < BUSY_ELSEWHERE_S:
            active.setdefault(int(PACK.trip_block[k]), []).append(int(PACK.trip_start[k]))
    trips, unmatched = [], 0
    for u in ups:
        key = (u["trip"], u["start_date"])
        s = PACK.trip(u["trip"])
        unmatched += s is None
        start = end = None
        if s is not None and u["start_date"]:
            o = nc.origin(u["start_date"]) + s.start
            start, end = int(o), int(o + s.off[-1])
        bus, b = on.get(key), buses.get(key)
        chance, missed = risk.get(key, (None, 0))
        status = trip_status(u, s, bus, now, veh, active, start, end, chance)
        d = nc.current_delay(b) if b is not None else None
        trips.append({"trip": u["trip"], "start_date": u["start_date"], "route_id": u["route"], "route": ROUTE_NAME.get(u["route"], u["route"]),
                      "headsign": s.head if s else "", "status": status, "delay_s": None if d is None else round(d),
                      "waiting": bool(b is not None and b.at_terminal), "sched_start": start, "sched_end": end,
                      "bus": bus, "b": b, "sched": s, "stops": u["stops"], "risk": chance, "missed": missed, "assigned": bool(u["vehicle"])})
    inc("ghostbus_feed_refresh_total")
    return {"at": time.time(), "feed_ts": min(vt, tt), "now": now, "trips": trips, "vehicles": veh, "ctx": nc.context(list(buses.values())),
            "unmatched": unmatched, "duplicates": dup, "refresh_ms": round((time.perf_counter() - t) * 1000, 1),
            "fetch_ms": round((fetched - t) * 1000, 1), "process_ms": round((time.perf_counter() - fetched) * 1000, 1),
            "by_trip": {t_["trip"]: t_ for t_ in trips}}


def _refresh_or_keep() -> None:
    """Replace _feed; on failure keep the last good one, or raise once that is too old. Caller holds _lock."""
    global _feed
    try:
        _feed = _refresh()
    except Exception as e:
        inc("ghostbus_feed_fallback_total", reason=type(e).__name__)
        obs.log("warning", "feed_refresh_failed", error=type(e).__name__, message=str(e)[:200], last_good_age_s=round(time.time() - _feed["feed_ts"]) if "trips" in _feed else None)
        if "trips" not in _feed or time.time() - _feed["feed_ts"] > UNUSABLE_FEED_S:
            raise HTTPException(503, "The agency's live feed is unavailable right now.", headers={"Retry-After": "30"})
        _feed["at"] = time.time() - FEED_TTL_S + 5  # retry in 5 s


def snapshot() -> dict:
    """The current state of the network. One request refreshes it; the others are answered from the last one.

    The refresh runs inside the request that needs it, never in a background thread: a serverless instance is frozen
    as soon as its responses are sent, so a thread left running stops mid-download and finishes minutes later. Riders
    rarely wait for it, because the CDN answers from its own copy while it asks for a new one."""
    s, age = _feed, time.time() - _feed["at"]
    if "trips" in s and age < FEED_TTL_S:
        return s
    if not _lock.acquire(blocking=False):
        if "trips" in s and age < SERVE_WHILE_REFRESHING_S:
            return s
        if not _lock.acquire(timeout=5 if "trips" in s and time.time() - s["feed_ts"] < UNUSABLE_FEED_S else 25):
            if "trips" in s:
                return s
            raise HTTPException(503, "The agency's live feed is unavailable right now.", headers={"Retry-After": "30"})
    try:
        if "trips" not in _feed or time.time() - _feed["at"] >= FEED_TTL_S:
            _refresh_or_keep()
        return _feed
    finally:
        _lock.release()


def meta(s: dict) -> dict:
    age = int(time.time()) - s["feed_ts"]
    return {"feed_time": s["feed_ts"], "feed_age_s": age, "stale": age > STALE_FEED_S}


def predicted(s: dict, t: dict) -> dict[int, tuple]:
    """{stop index: (eta, early, late)} epoch seconds for one tracked trip."""
    b = t["b"]
    if b is None or t["status"] != "tracked" or b.report_age > MAX_GPS_AGE_S or b.off_route > 500 or time.time() - s["feed_ts"] > 180:
        return {}
    if "pred" not in t:
        k, X = nc.features(b, s["ctx"])
        out = {}
        if len(k):
            X = np.hstack([X, MODEL["habits"].of(b, k, PACK.meta["stops"])])
            off = b.eta[k]
            h = (off - b.now) / 60
            w = MODEL["widen"][np.clip(np.searchsorted(BANDS, h, "right") - 1, 0, len(BANDS) - 2)]
            c = predict(MODEL["point"], X)
            lo, hi = np.minimum(predict(MODEL["q10"], X) - w, c), np.maximum(predict(MODEL["q90"], X) + w, c)
            # a bus cannot reach a later stop before an earlier one
            mono = lambda v: np.maximum.accumulate(np.maximum(off + v * 60, b.now))
            out = {int(i): (int(a), int(e), int(l)) for i, a, e, l in zip(k, mono(c), mono(lo), mono(hi))}
            inc("ghostbus_predictions_total", len(k))
        t["pred"] = out
    return t["pred"]


def by_stop(t: dict) -> dict[int, int]:
    """{index in the schedule: official epoch} for one trip."""
    s = t["sched"]
    if s is None:
        return {}
    ix = {int(q): i for i, q in enumerate(s.seq)}
    return {ix[q]: a for q, a in t["stops"] if q in ix}


mins = lambda v: None if v is None else round(v / 60)


@app.get("/api/summary")
def summary():
    s = snapshot()
    by: dict[str, int] = {}
    for t in s["trips"]:
        by[t["status"]] = by.get(t["status"], 0) + 1
    g = [t for t in s["trips"] if t["status"] == "likely_ghost"]
    late = sum(t["status"] == "tracked" and (t["delay_s"] or 0) >= 600 for t in s["trips"])
    return cached({**meta(s), "buses_reporting": len(s["vehicles"]), "trips_predicted": len(s["trips"]), "by_status": by,
                   "likely_ghosts": len(g), "ghost_routes": len({t["route"] for t in g}), "late_10min": late})


@app.get("/api/vehicles")
def vehicles():
    s = snapshot()
    now, out = time.time(), []
    for v in s["vehicles"].values():
        t = s["by_trip"].get(v["trip"]) if v["trip"] else None
        if t is not None and t["bus"] is not v:
            t = None
        out.append([v["id"], round(v["lat"], 5), round(v["lon"], 5), ROUTE_NAME.get(v["route"], v["route"] or ""), t["headsign"] if t else "",
                    t["delay_s"] if t else None, int(t["waiting"]) if t else 0, v["ts"], v["trip"]])
    return cached({**meta(s), "server_time": int(now),
                   "fields": ["id", "lat", "lon", "route", "headsign", "delay_s", "waiting", "report_ts", "trip"], "vehicles": out})


@app.get("/api/trip")
def trip(trip: str = Query(..., max_length=40)):
    s = snapshot()
    t = s["by_trip"].get(trip)
    if t is None or t["sched"] is None:
        raise HTTPException(404, "that trip is not in the live feed")
    off, p, sc = by_stop(t), predicted(s, t), t["sched"]
    now = s["now"]
    st = [{"stop_id": PACK.meta["stops"][sc.stop[i]], "name": NAMES[sc.stop[i]], "official": off[i],
           "ours": p[i][0] if i in p else None, "early": p[i][1] if i in p else None, "late": p[i][2] if i in p else None}
          for i in sorted(off) if off[i] >= now][:12]
    a, b = PACK.shape_end[sc.shape], PACK.shape_end[sc.shape + 1]
    return cached({**meta(s), "trip": trip, "route": t["route"], "headsign": t["headsign"], "status": t["status"], "waiting": t["waiting"],
                   "delay_min": mins(t["delay_s"]), "departs": t["sched_start"] if t["waiting"] else None,
                   "report_ts": t["bus"]["ts"] if t["bus"] else None, "stops": st, "path": path(a, b)})


def path(a: int, b: int, tol: float = 6.0) -> list:
    """Route shape as [lon, lat], simplified to `tol` metres (Douglas-Peucker)."""
    x, y = PACK.sx[a:b], PACK.sy[a:b]
    keep, stack = {0, b - a - 1}, [(0, b - a - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        dx, dy = x[j] - x[i], y[j] - y[i]
        n = math.hypot(dx, dy)
        px, py = x[i + 1:j] - x[i], y[i + 1:j] - y[i]
        d = np.abs(dx * py - dy * px) / n if n > 0 else np.hypot(px, py)
        k = int(np.argmax(d))
        if d[k] > tol:
            keep.add(i + 1 + k)
            stack += [(i, i + 1 + k), (i + 1 + k, j)]
    k = np.array(sorted(keep)) + a
    return [[round(float(o), 5), round(float(l), 5)] for l, o in zip(PACK.shape_lat[k], PACK.shape_lon[k])]


@app.get("/api/route")
def route(route: str = Query(..., max_length=60)):
    m = np.isin(PACK.trip_route, route_ids(route))
    sh, n = np.unique(PACK.pat_shape[PACK.prof_pat[PACK.trip_prof[m]]], return_counts=True)
    keep = sh[np.argsort(-n)][:6]
    return cached({"route": route, "paths": [path(PACK.shape_end[i], PACK.shape_end[i + 1]) for i in keep]}, s_maxage=86400)


@app.get("/api/ghosts")
def ghosts():
    s = snapshot()
    out = [{"route": t["route"], "headsign": t["headsign"], "trip": t["trip"], "sched_start": t["sched_start"],
            "minutes_overdue": round((s["now"] - t["sched_start"]) / 60), "chance_pct": round(100 * t["risk"]), "trips_missed_before": t["missed"]}
           for t in s["trips"] if t["status"] == "likely_ghost"]
    out.sort(key=lambda g: (g["route"], g["sched_start"]))
    return cached({**meta(s), "ghosts": out})


@app.get("/api/late")
def late(min_minutes: int = Query(10, ge=1, le=120)):
    s = snapshot()
    out = [{"route": t["route"], "headsign": t["headsign"], "trip": t["trip"], "vehicle": t["bus"]["id"], "delay_min": round(t["delay_s"] / 60)}
           for t in s["trips"] if t["status"] == "tracked" and min_minutes * 60 <= (t["delay_s"] or 0) < 3 * 3600]
    out.sort(key=lambda x: -x["delay_min"])
    return cached({**meta(s), "late": out[:30]})


@app.get("/api/stops")
def stops(q: str = Query(..., min_length=2, max_length=80)):
    ql = q.lower().replace(" and ", " & ")
    return cached([{"stop_id": i, "name": n} for i, n in zip(PACK.meta["stops"], NAMES) if ql in n.lower() or i == q][:12], s_maxage=86400)


def route_ids(name: str) -> list[int]:
    ids = [i for i, n in enumerate(PACK.meta["route_names"]) if n.lower() == name.lower()]
    if not ids:
        raise HTTPException(404, "unknown route")
    return ids


def departures(si: int, rids: list[int], day: str) -> list[tuple]:
    """Every scheduled (time, trip, place of the stop in the trip, headsign) of a route at a stop on one service day."""
    m, o, out = np.isin(PACK.trip_route, rids) & PACK.services(day)[PACK.trip_svc], nc.origin(day), []
    ix = np.nonzero(m)[0]
    for pr in np.unique(PACK.trip_prof[ix]):
        pa = PACK.prof_pat[pr]
        for at in np.nonzero(PACK.pat_stop[PACK.pat_end[pa]:PACK.pat_end[pa + 1] - 1] == si)[0]:  # the last stop is no departure
            off = int(PACK.prof_off[PACK.prof_end[pr] + at])
            out += [(o + int(PACK.trip_start[k]) + off, TRIP_IDS[k], int(at), PACK.meta["heads"][PACK.trip_head[k]]) for k in ix[PACK.trip_prof[ix] == pr]]
    return sorted(out)


def service_day(now: float, plus: int = 0) -> str:
    return (dt.datetime.fromtimestamp(now, nc.TZ).date() + dt.timedelta(days=plus)).strftime("%Y%m%d")


def timetable(si: int, rids: list[int], now: float, skip: set, n: int = 3) -> list[dict]:
    """The next n scheduled departures of a route from a stop, for when nothing is live yet."""
    out = []
    for back in (-1, 0, 1, 2, 3):  # yesterday's service day runs past midnight; some routes skip weekends
        day = service_day(now, back)
        out += [{"time": when, "headsign": head, "dir": int(PACK.trip_dir[PACK.ix[trip]])} for when, trip, _, head in departures(si, rids, day) if when > now and (trip, day) not in skip]
        if len(out) >= n:
            break
    return sorted(out, key=lambda x: x["time"])[:n]


def arrivals_at(s: dict, si: int, horizon_min: int = 60, route: str | None = None) -> dict:
    """What is coming to one stop, and with a route also what its timetable says next. s: snapshot(), or EMPTY without live data."""
    rids = route_ids(route) if route else None
    now, out = time.time(), []
    for t in s["trips"]:
        if t["status"] == "ended" or t["sched"] is None or (route and t["route"].lower() != route.lower()):
            continue
        at = np.nonzero(t["sched"].stop == si)[0]
        if not len(at):
            continue
        off = by_stop(t)
        for i in at:
            eta = off.get(int(i))
            if eta is None or eta <= s["now"] - 60 or eta > now + horizon_min * 60:
                continue
            if t["b"] is not None and i < t["b"].cur:
                continue  # already passed
            p = predicted(s, t).get(int(i))
            out.append({"trip": t["trip"], "route": t["route"], "headsign": t["headsign"], "status": t["status"], "waiting": t["waiting"],
                        "official": eta, "ours": p[0] if p else None, "early": p[1] if p else None, "late": p[2] if p else None,
                        "delay_min": mins(t["delay_s"]), "departs": t["sched_start"] if t["waiting"] else None,
                        "report_ts": t["bus"]["ts"] if t["bus"] else None, "day": t["start_date"], "start": t["sched_start"],
                        "risk": None if t["risk"] is None else round(t["risk"], 2), "missed": t["missed"], "full": t["bus"]["full"] if t["bus"] else None})
    out.sort(key=lambda a: a["ours"] or a["official"])
    extra = {}
    if route:
        # trips the feed already covers are either listed above or known not to be coming
        shown = {a["trip"] for a in out}
        skip = {(t["trip"], t["start_date"]) for t in s["trips"] if t["trip"] in shown or t["status"] in ("ended", "canceled", "likely_ghost")}
        extra = {"route": PACK.meta["route_names"][rids[0]], "scheduled": timetable(si, rids, now, skip)}
    return {**extra, "arrivals": out[:25]}


@app.get("/api/arrivals")
def arrivals(stop_id: str = Query(..., max_length=20), horizon_min: int = Query(60, ge=5, le=120), route: str | None = Query(None, max_length=60)):
    si = PACK.stop_index.get(stop_id)
    if si is None:
        raise HTTPException(404, "unknown stop")
    if route:
        route_ids(route)
    s = snapshot()
    return cached({**meta(s), "server_time": int(time.time()), "stop_id": stop_id, "stop": NAMES[si], **arrivals_at(s, si, horizon_min, route)})


# ---------------------------------------------------------------- for AI assistants
HELPER = helper.Helper(sys.modules[__name__])
_asked: list[float] = []


@app.post("/mcp")
@app.post("/api/mcp")
async def mcp(request: Request):
    """The tools of _helper.py for any assistant that speaks the Model Context Protocol. Public data, read only, no account, so any origin may ask."""
    raw, now = await request.body(), time.time()
    if len(raw) > mcp_http.MAX_BYTES:
        raise HTTPException(413, "That request is too long.")
    _asked[:] = [t for t in _asked if now - t < 60]
    if len(_asked) >= 300:
        raise HTTPException(429, "Too many questions at once. Try again in a minute.", headers={"Retry-After": "30"})
    _asked.append(now)

    def call(name: str, args: dict) -> tuple[str, bool]:
        try:
            out = HELPER.call(name, args)
        except helper.Unclear as e:
            inc("ghostbus_tool_calls_total", tool=name, result="unclear")
            return str(e), True
        inc("ghostbus_tool_calls_total", tool=name, result="answered" if out.get("found", True) else "not found")
        return json.dumps(out, ensure_ascii=False), False
    code, body = await run_in_threadpool(mcp_http.answer, raw, request.headers, helper.TOOLS, call, {"name": "ghost-bus", "title": "Ghost Bus", "version": "1.0.0", "websiteUrl": helper.SITE}, helper.ABOUT)
    return Response(status_code=code) if body is None else JSONResponse(body, code, headers={"Cache-Control": "no-store"})


@app.get("/api/predictions")
def predictions(horizon_min: float = Query(10, ge=2, le=29)):
    """One prediction per tracked bus, for the stop closest to the horizon. scripts/monitor.py scores these against reality."""
    s = snapshot()
    out = []
    for t in s["trips"]:
        p = predicted(s, t)
        if not p:
            continue
        b = t["b"]
        i = min(p, key=lambda j: abs(b.eta[j] - b.now - horizon_min * 60))
        if abs(b.eta[i] - b.now - horizon_min * 60) <= 90:
            out.append([t["trip"], t["start_date"], int(t["sched"].seq[i]), int(b.eta[i]), *p[i]])
    return cached({**meta(s), "at": s["now"], "model": MODEL["info"], "fields": ["trip", "start_date", "stop_seq", "official", "ours", "early", "late"], "predictions": out})


# ---------------------------------------------------------------- Commute Watch
EMPTY = {"trips": [], "by_trip": {}}  # no live data: only the timetable


def commute_state(s: dict, si: int, rids: list[int], hhmm: str, now: float) -> dict:
    """How one regular bus is doing right now: the route's departure from this stop closest to the nearest hh:mm."""
    goal = min((nc.origin(service_day(now, k)) + int(hhmm[:2]) * 3600 + int(hhmm[3:]) * 60 for k in (-1, 0, 1)), key=lambda g: abs(g - now))
    d = [x for k in (-1, 0) for x in departures(si, rids, service_day(goal, k))]  # yesterday's service day runs past midnight
    if not d or abs(min(d, key=lambda x: abs(x[0] - goal))[0] - goal) > 10 * 60:
        return {"state": "no_service", "sched": int(goal)}
    sched, tid, i, head = min(d, key=lambda x: abs(x[0] - goal))
    t = s["by_trip"].get(tid)
    eta = predicted(s, t).get(i) if t is not None and t["status"] == "tracked" else None
    official = by_stop(t).get(i) if t is not None else None
    out = {"state": cw.judge(t, i, sched, eta, official), "official": official, "trip": tid, "headsign": head, "sched": sched, "missed": t["missed"] if t is not None else 0}
    if t is None and now > sched + 120:
        out["state"] = "passed"
    if eta:
        out |= {"eta": eta[0], "early": eta[1], "late": eta[2]}
    if out["state"] in ("canceled", "missing", "not_left"):  # what to take instead: only a bus that GPS has confirmed
        later = []
        for u in s["trips"]:
            if u["status"] == "tracked" and u["trip"] != tid and u["sched"] is not None and u["route_id"] in {PACK.meta["routes"][r] for r in rids}:
                later += [p for k in np.nonzero(u["sched"].stop == si)[0] if (p := predicted(s, u).get(int(k))) and p[0] > max(now, sched - 300)]
        if later:
            out["next"] = dict(zip(("eta", "early", "late"), min(later)))
    return out


HHMM = Query(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


@app.get("/api/commute/check")
def commute_check(stop_id: str = Query(..., max_length=20), route: str = Query(..., max_length=60), at: str = HHMM):
    si = PACK.stop_index.get(stop_id)
    if si is None:
        raise HTTPException(404, "unknown stop")
    rids, s = route_ids(route), snapshot()
    return cached({**meta(s), "server_time": int(time.time()), "route": PACK.meta["route_names"][rids[0]], "stop_id": stop_id, "stop": NAMES[si], "at": at,
                   **commute_state(s, si, rids, at, s["now"])})


@app.get("/api/commute/times")
def commute_times(stop_id: str = Query(..., max_length=20), route: str = Query(..., max_length=60)):
    """The departures someone can choose from: the route's times at this stop on the next weekday and weekend days."""
    si = PACK.stop_index.get(stop_id)
    if si is None:
        raise HTTPException(404, "unknown stop")
    rids, now, out = route_ids(route), time.time(), {}
    local = lambda t: dt.datetime.fromtimestamp(t, nc.TZ)
    for plus in range(7):
        day = service_day(now, plus)
        wd = dt.datetime.strptime(day, "%Y%m%d").weekday()
        kind = "weekday" if wd < 5 else "saturday" if wd == 5 else "sunday"
        t = sorted({f"{local(x[0]):%H:%M}" for k in (-1, 0) for x in departures(si, rids, service_day(now, plus + k)) if f"{local(x[0]):%Y%m%d}" == day})
        if len(t) > len(out.get(kind, [])):  # a holiday inside the week must not hide the normal timetable
            out[kind] = t
    return cached({"route": PACK.meta["route_names"][rids[0]], "stop_id": stop_id, "times": out}, s_maxage=3600)


# A watched commute is one schedule on the platform: its cron says when to wake up, its payload holds what to check and
# whom to tell. Nothing else is stored anywhere. worker.py does the checking. The random part of the name is known only
# to the browser that made it, and is what lets that browser delete it.
WATCH, MAX_WATCHED, MAX_PER_DEVICE = "commutes", 800, 10


class Subscription(BaseModel):
    endpoint: str
    p256dh: str
    auth: str
    vapid: str


class WatchBody(BaseModel):
    stop_id: str = Field(max_length=20)
    route: str = Field(max_length=60)
    at: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    days: list[Literal[0, 1, 2, 3, 4, 5, 6]] = Field(min_length=1, max_length=7)
    subscription: Subscription


def schedules():
    if not os.environ.get("VERCEL"):
        raise HTTPException(501, "Phone alerts work only on ghost-bus-one.vercel.app. This copy of the site has no scheduler.")
    import vercel.schedules.sync as vs
    return vs


def device(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode()).hexdigest()[:16]


@app.post("/api/commute/watch")
def commute_watch(body: WatchBody):
    si, rids, sub = PACK.stop_index.get(body.stop_id), route_ids(body.route), body.subscription.model_dump()
    if si is None:
        raise HTTPException(404, "unknown stop")
    if not cw.valid_subscription(sub):
        raise HTTPException(400, "This browser's notification address was not accepted.")
    if not any(commute_state(EMPTY, si, rids, body.at, time.time() + 86400 * k)["state"] != "no_service" for k in range(7)):
        raise HTTPException(400, "That bus does not leave this stop at that time.")
    route, vs = PACK.meta["route_names"][rids[0]], schedules()
    try:
        names = [x.name for x in vs.query_schedules(namespace=WATCH, page_size=100)]
        if len(names) >= MAX_WATCHED:
            raise HTTPException(503, "Alerts are full right now. Your commute is still saved on this device.")
        if sum(n.startswith(device(sub["endpoint"])) for n in names) >= MAX_PER_DEVICE:
            raise HTTPException(400, f"You can watch up to {MAX_PER_DEVICE} commutes on one device.")
        # the first notification doubles as the test that this browser can be reached
        clock = dt.datetime.strptime(body.at, "%H:%M").strftime("%I:%M %p").lstrip("0")
        if cw.push(sub, f"{route} · {NAMES[si]}", f"Watching your {clock} bus. You will hear from us only when something is wrong.", "/", "welcome") != "sent":
            raise HTTPException(502, "A test notification could not be sent to this browser. Try turning alerts on again.")
        name = f"{device(sub['endpoint'])}-{secrets.token_urlsafe(18)}"
        vs.create_schedule(name, topic=WATCH, cron=cw.cron(body.at, body.days), timezone="America/Los_Angeles", namespace=WATCH,
                           payload={"stop_id": body.stop_id, "route": route, "at": body.at, "sub": sub})
    except vs.SchedulesError as e:
        inc("ghostbus_watch_errors_total", reason=type(e).__name__)
        obs.log("error", "alert_not_saved", error=type(e).__name__, group=ERRORS.add("server", f"{type(e).__name__} saving an alert", obs.where(e)))
        raise HTTPException(503, "Alerts cannot be saved right now. Try again in a few minutes.")
    return JSONResponse({"id": name}, headers={"Cache-Control": "no-store"})


class WatchId(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f]{16}-[A-Za-z0-9_-]{24}$")


@app.post("/api/commute/unwatch")
def commute_unwatch(body: WatchId):
    vs = schedules()
    try:
        vs.delete_schedule(body.id, namespace=WATCH)
    except vs.ScheduleNotFoundError:
        pass
    except vs.SchedulesError:
        raise HTTPException(503, "Alerts could not be turned off right now. Try again in a few minutes.")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@app.get("/api/commute/stats")
def commute_stats():
    """How much Commute Watch is used: counts only. How long commutes stay watched is the measure of repeat use."""
    now, out = time.time(), {"watched": None, "watched_7_days": None, "watched_28_days": None, "devices": None, "alerts": {}}
    if os.environ.get("VERCEL"):
        try:
            l = [(x.name, now - x.created_at.timestamp()) for x in schedules().query_schedules(namespace=WATCH, page_size=100)]
            out |= {"watched": len(l), "devices": len({n[:16] for n, _ in l}), **{f"watched_{d}_days": sum(a >= d * 86400 for _, a in l) for d in (7, 28)}}
            for k in range(-6, 1):
                if n := _cache().get(f"alerts-{service_day(now, k)}"):
                    out["alerts"][service_day(now, k)] = n
        except Exception as e:
            inc("ghostbus_watch_errors_total", reason=type(e).__name__)
    return cached(out, s_maxage=300)


# ---------------------------------------------------------------- rider reports
# GPS cannot say whether a silent bus came. A rider at the stop can. Reports carry no name, address or device; they wait in the
# platform's queue for 7 days, where scripts/monitor.py collects them, and scripts/reports.py compares them with what we said.
REPORTS, REPORT_DAYS = "reports", 7
_reported: list[float] = []


def report_queue():
    """One place for the reports of every deployment and instance; None on a copy of the site without the platform's queue."""
    if not os.environ.get("VERCEL"):
        return None
    from vercel.queue.sync import ALL_DEPLOYMENTS, QueueClient
    return QueueClient(region="iad1", deployment=ALL_DEPLOYMENTS)


class Report(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f]{16}$")      # random, made by the page for this one answer: a repeat is dropped
    stop_id: str = Field(max_length=20)
    trip: str = Field(max_length=40)
    day: str = Field(pattern=r"^\d{8}$")
    came: bool
    said: Literal["tracked", "upcoming", "overdue", "likely_ghost", "untracked", "late_start", "no_gps", "canceled"]  # what the page showed last
    due: int                                         # and the time it gave


@app.post("/api/report", status_code=204)
def report(body: Report):
    """Did the bus come? Only for a bus that was due here within the last hour."""
    now, t, si = time.time(), PACK.trip(body.trip), PACK.stop_index.get(body.stop_id)
    if t is None or si is None or si not in t.stop:
        raise HTTPException(404, "that bus does not serve this stop")
    if not now - 3600 <= body.due <= now + 600 or body.day not in (service_day(now), service_day(now, -1)):
        raise HTTPException(400, "Reports are for buses due within the last hour.")
    _reported[:] = [x for x in _reported if now - x < 60]
    if len(_reported) >= 30:
        raise HTTPException(429, "Too many reports at once. Try again in a minute.")
    _reported.append(now)
    live = _feed.get("by_trip", {}).get(body.trip)
    row = {**body.model_dump(), "at": int(now), "route": t.route_name, "gps_today": body.trip in MEMORY.seen.get(body.day, ()), "status_now": live["status"] if live else None}
    q = report_queue()
    if q is None:
        raise HTTPException(501, "This copy of the site has nowhere to keep reports.")
    from vercel.queue.sync import DuplicateIdempotencyKeyError, QueueError
    try:
        q.send(REPORTS, row, retention=REPORT_DAYS * 86400, idempotency_key=body.id)
    except DuplicateIdempotencyKeyError:
        return  # the same answer again: already kept
    except QueueError as e:
        obs.log("error", "report_not_saved", error=type(e).__name__, group=ERRORS.add("server", f"{type(e).__name__} saving a report", obs.where(e)))
        raise HTTPException(503, "Your report could not be saved right now.")
    inc("ghostbus_rider_reports_total", came=str(body.came))


@app.get("/api/reports")
def reports(probe: str = Query("", max_length=16)):
    """Every report of the last 7 days, as sent. Reading them removes nothing. An id that begins with eight zeros is scripts/smoke.py
    checking after a deploy that a report really is kept: never listed as a rider's, only for ?probe=<id>."""
    out, q = {}, report_queue()
    if q is not None:
        group = f"read-{secrets.token_hex(6)}"  # a new reader starts at the oldest message still kept
        for _ in range(100):
            got = [d.accept().payload for d in q.poll(REPORTS, group, limit=10)]  # accepted, never acknowledged
            if not got:
                break
            out |= {r["id"]: r for r in got if (r["id"] == probe if probe else not r["id"].startswith("0" * 8))}
    return cached({"days": REPORT_DAYS, "reports": sorted(out.values(), key=lambda r: r["at"])}, s_maxage=600)


# ---------------------------------------------------------------- health
@app.get("/api/health")
def health():
    checks, s = {}, None
    try:
        s = snapshot()
        m = meta(s)
        checks["feed"] = {"ok": not m["stale"], "age_s": m["feed_age_s"]}
        checks["refresh"] = {"ok": s["refresh_ms"] < SLOW_REFRESH_MS, "fetch_ms": s["fetch_ms"], "process_ms": s["process_ms"]}
        un = s["unmatched"] / max(1, len(s["trips"]))
        checks["schedule"] = {"ok": un < 0.02, "unmatched_trips_pct": round(100 * un, 2)}  # rises when the agency publishes a new schedule
    except HTTPException as e:
        checks["feed"] = {"ok": False, "error": e.detail}
    try:
        checks["engine"] = {"ok": db().stats()["segments"] > 0} if ARCHIVE.exists() or os.environ.get("VERCEL") else {"ok": True, "archive": "none in this copy"}
    except Exception as e:
        checks["engine"] = {"ok": False, "error": str(e)}
    ok = all(c["ok"] for c in checks.values())
    with _mlock:
        reqs = {p: sum(h[:-1]) for p, h in _hist.items()}
        tot = {k[0]: 0.0 for k in _count}
        for k, v in _count.items():
            tot[k[0]] += v
    day = service_day(time.time() - 4 * 3600)  # at 1 AM last evening's service is still running, and nothing of the new day
    body = {"ok": ok, "checks": checks, "model": MODEL["info"], "memory": {"shared": _shared["ok"], "trips_seen_today": len(MEMORY.seen.get(day, ())), "looks_today": MEMORY.between(nc.origin(day), time.time() + 60)}, "refresh_ms": s and s["refresh_ms"],
            "reports_last_poll": s and len(s["vehicles"]), "duplicates_last_poll": s and s["duplicates"],
            "instance": {"id": INSTANCE, "uptime_s": round(time.time() - STARTED), "requests": reqs, "totals": tot},
            "version": os.environ.get("VERCEL_GIT_COMMIT_SHA", "")[:7] or os.environ.get("VERCEL_DEPLOYMENT_ID", "local")}
    return JSONResponse(body, 200 if ok else 503, headers={"Cache-Control": "no-store"})


class ClientError(BaseModel):
    message: str = Field(max_length=300)
    where: str = Field("", max_length=80)


_told: list[float] = []  # when browsers reported errors to this instance


@app.post("/api/client-error", status_code=204)
def client_error(body: ClientError):
    """A script error on a rider's device. At most 30 a minute per instance are kept, so nobody can fill the log."""
    now = time.time()
    _told[:] = [t for t in _told if now - t < 60]
    if len(_told) < 30:
        _told.append(now)
        obs.log("error", "browser", message=body.message, where=body.where, group=ERRORS.add("browser", body.message, body.where))


@app.get("/api/errors")
def errors():
    """What broke today and yesterday (UTC), grouped. .github/workflows/watch.yml fails when something new shows up here."""
    return JSONResponse({"days": ERRORS.report()}, headers={"Cache-Control": "no-store"})


@app.get("/api/metrics")
def metrics():
    """Prometheus exposition. Serverless: every counter belongs to one instance, so each series carries its id."""
    try:
        snapshot()  # a scrape often starts a fresh instance, which would otherwise have no feed gauges to report
    except HTTPException:
        pass  # the agency is down: still report the counters
    L, seen = [], set()
    lab = lambda ls: "{" + ",".join(f'{k}="{v}"' for k, v in (*ls, ("instance_id", INSTANCE))) + "}"
    with _mlock:
        for (n, ls), v in sorted(_count.items()):
            if n not in seen:
                L.append(f"# TYPE {n} counter")
                seen.add(n)
            L.append(f"{n}{lab(ls)} {v:g}")
        L.append("# TYPE ghostbus_http_request_duration_seconds histogram")
        for p, h in sorted(_hist.items()):
            c = 0
            for b, x in zip((*BUCKETS, "+Inf"), h[:-1]):
                c += x
                L.append(f"ghostbus_http_request_duration_seconds_bucket{lab((('path', p), ('le', b)))} {c}")
            L.append(f"ghostbus_http_request_duration_seconds_sum{lab((('path', p),))} {h[-1]:.6f}")
            L.append(f"ghostbus_http_request_duration_seconds_count{lab((('path', p),))} {c}")
    f = _feed
    if "trips" in f:
        g = {"ghostbus_feed_age_seconds": time.time() - f["feed_ts"], "ghostbus_buses_reporting": len(f["vehicles"]),
             "ghostbus_trips_predicted": len(f["trips"]), "ghostbus_unmatched_trips": f["unmatched"], "ghostbus_refresh_seconds": f["refresh_ms"] / 1000,
             "ghostbus_likely_ghosts": sum(t["status"] == "likely_ghost" for t in f["trips"])}
        for k, v in g.items():
            L += [f"# TYPE {k} gauge", f"{k}{lab(())} {v:g}"]
    return PlainTextResponse("\n".join(L) + "\n", headers={"Cache-Control": "no-store"}, media_type="text/plain; version=0.0.4")


# ---------------------------------------------------------------- GhostQL on the archive
_db = None
_db_lock = threading.Lock()


def db():
    """Open the bundled GhostDB snapshot. The engine takes a write lock on its directory and
    the deployment bundle is read-only, so the snapshot is unpacked to /tmp once per instance."""
    global _db
    with _db_lock:
        if _db is None:
            if not ARCHIVE.exists():
                raise HTTPException(501, "This copy of the site was built without the archive of past bus positions.")
            os.environ.setdefault("GHOSTDB_LIB", str(ROOT / "engine" / "libghostdb.so"))
            from _ghostdb import GhostDB  # after GHOSTDB_LIB is set
            tmp = Path(os.environ.get("GHOSTDB_TMP", "/tmp")) / f"ghostdb-{os.getpid()}"
            if not (tmp / "ghostdb").exists():
                part = tmp.with_suffix(".part")  # unpack aside, then rename: never open a half-written snapshot
                with tarfile.open(ARCHIVE) as tf:
                    tf.extractall(part, filter="data")
                part.rename(tmp)
            _db = GhostDB(str(tmp / "ghostdb"))
        return _db


class QueryBody(BaseModel):
    sql: str


@app.post("/api/query")
def query(body: QueryBody):
    sql = body.sql.strip().rstrip(";")
    if not sql or len(sql) > 2000:
        raise HTTPException(400, "query must be 1-2000 characters")
    if not sql.lower().startswith(("select", "explain")):
        raise HTTPException(400, "only SELECT and EXPLAIN are allowed")
    from_db = db()
    from _ghostdb import GhostDBError
    t0 = time.perf_counter()
    try:
        with _db_lock:
            if sql.lower().startswith("explain"):
                return {"plan": from_db.explain(sql[len("explain"):].strip())}
            r = from_db.query(sql)
    except GhostDBError as e:
        raise HTTPException(400, str(e))
    rows = [[None if (isinstance(x, float) and x != x) else x for x in row] for row in r.rows[:500]]
    return {"columns": r.columns, "rows": rows, "row_count": len(r.rows), "truncated": len(r.rows) > 500,
            "stats": r.stats, "wall_ms": round((time.perf_counter() - t0) * 1000, 2)}


@app.get("/api/archive")
def archive():
    s = db().stats()
    enc = sum(s["column_bytes"].values())
    return cached({"rows": s["rows"], "blocks": s["blocks"], "segments": s["segments"], "encoded_bytes": enc,
                   "bytes_per_sealed_row": round(enc / max(1, s["sealed_rows"]), 2), "routes": ROUTE_NAME}, s_maxage=3600)
