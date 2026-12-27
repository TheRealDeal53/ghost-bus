"""Ghost Bus Live: serverless API (Vercel Python, FastAPI).

Reads King County Metro's public GTFS-realtime feeds on demand, classifies every trip the
official feed is predicting, and predicts each arrival with a calibrated range:

  tracked       a bus is reporting GPS on this trip (waiting = still at its first stop)
  upcoming      not due to start yet (start + 10 min grace not reached)
  late_start    its assigned bus is still finishing an earlier trip
  likely_ghost  past start + 10 min, still predicted to riders, no bus reporting on it
                and its assigned bus is not running anything else
  canceled      the agency marked it CANCELED

Feeds are cached 20 s per instance and responses carry CDN cache headers, so the agency is
polled a few times a minute at most, whatever the traffic. If the agency fails, the last good
snapshot is served for up to 10 minutes, marked stale, and arrival predictions are withheld
once it is too old to trust. /api/query runs GhostQL on archived positions in the C++ engine.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys
import tarfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # the vendored modules next to this file
import _nowcast as nc  # noqa: E402
from _schedpack import Pack  # noqa: E402
from _trees import predict  # noqa: E402

VP_URL = os.environ.get("VP_URL", "https://s3.amazonaws.com/kcm-alerts-realtime-prod/vehiclepositions.pb")
TU_URL = os.environ.get("TU_URL", "https://s3.amazonaws.com/kcm-alerts-realtime-prod/tripupdates.pb")
FEED_TTL_S = float(os.environ.get("FEED_TTL_S", 20))
SERVE_WHILE_REFRESHING_S = 45  # answer from the last snapshot up to this old while a new one is fetched
STALE_FEED_S = 90       # shown as stale
UNUSABLE_FEED_S = 600   # an outage longer than this returns 503 instead of old data
GRACE_S = 600           # same rules as the batch ghost-trip analysis in the repo
BUSY_ELSEWHERE_S = 600
MAX_GPS_AGE_S = 300     # do not predict from a bus that has gone quiet
BANDS = np.array([0, 2, 5, 10, 15, 20, 30.01])

PACK = Pack(ROOT / "data" / "schedpack.npz")
NAMES = PACK.meta["stop_names"]
TRIP_IDS = list(PACK.ix)
ROUTE_NAME = dict(zip(PACK.meta["routes"], PACK.meta["route_names"]))


def _load_model():
    z = np.load(ROOT / "data" / "nowcast.npz")
    if list(z["features"]) != nc.FEATURES:
        raise RuntimeError("model and feature code disagree")
    m = {"widen": z["widen"], "info": json.loads(str(z["info"]))}
    for k in z.files:
        if "." in k:
            a, b = k.split(".")
            m.setdefault(a, {})[b] = z[k]
    return m


MODEL = _load_model()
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
    code = 500
    try:
        r = await call_next(request)
        code = r.status_code
        return r
    finally:
        dt = time.perf_counter() - t
        route = request.scope.get("route")
        path = getattr(route, "path", "other")  # the template, never the raw URL: bounded labels, nothing personal
        inc("ghostbus_http_requests_total", path=path, code=str(code))
        with _mlock:
            h = _hist.setdefault(path, [0] * (len(BUCKETS) + 1) + [0.0])
            h[next((i for i, b in enumerate(BUCKETS) if dt <= b), len(BUCKETS))] += 1
            h[-1] += dt


def cached(payload, s_maxage: int = 20) -> JSONResponse:
    return JSONResponse(payload, headers={"Cache-Control": f"public, s-maxage={s_maxage}, stale-while-revalidate=40"})


# ---------------------------------------------------------------- live state
_lock = threading.Lock()
_feed: dict = {"at": 0.0}
_last_report: dict[str, int] = {}


def _fetch(url: str) -> bytes:
    for attempt in (0, 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ghostbus-live/2.0"})
            with urllib.request.urlopen(req, timeout=6) as r:
                return r.read()
        except Exception:
            inc("ghostbus_feed_fetch_errors_total")
            if attempt:
                raise
            time.sleep(0.3)


def _refresh() -> dict:
    t = time.perf_counter()
    vt, tt, veh, ups = nc.parse(_fetch(VP_URL), _fetch(TU_URL))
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
        asg = veh.get(u["vehicle"]) if u["vehicle"] else None
        busy = asg is not None and asg["trip"] and asg["trip"] != u["trip"] and now - asg["ts"] < BUSY_ELSEWHERE_S
        if u["canceled"]:
            status = "canceled"
        elif bus is not None:
            status = "tracked"
        elif start is None or now < start + GRACE_S:
            status = "upcoming"
        elif busy:
            status = "late_start"
        elif now <= end + 300:
            status = "likely_ghost"
        else:
            status = "ended"
        d = nc.current_delay(b) if b is not None else None
        trips.append({"trip": u["trip"], "start_date": u["start_date"], "route_id": u["route"], "route": ROUTE_NAME.get(u["route"], u["route"]),
                      "headsign": s.head if s else "", "status": status, "delay_s": None if d is None else round(d),
                      "waiting": bool(b is not None and b.at_terminal), "sched_start": start, "sched_end": end,
                      "bus": bus, "b": b, "sched": s, "stops": u["stops"]})
    inc("ghostbus_feed_refresh_total")
    return {"at": time.time(), "feed_ts": min(vt, tt), "now": now, "trips": trips, "vehicles": veh, "ctx": nc.context(list(buses.values())),
            "unmatched": unmatched, "duplicates": dup, "refresh_ms": round((time.perf_counter() - t) * 1000, 1),
            "by_trip": {t_["trip"]: t_ for t_ in trips}}


def _refresh_or_keep() -> None:
    """Replace _feed; on failure keep the last good one, or raise once that is too old. Caller holds _lock."""
    global _feed
    try:
        _feed = _refresh()
    except Exception as e:
        inc("ghostbus_feed_fallback_total", reason=type(e).__name__)
        if "trips" not in _feed or time.time() - _feed["feed_ts"] > UNUSABLE_FEED_S:
            raise HTTPException(503, "The agency's live feed is unavailable right now.", headers={"Retry-After": "30"})
        _feed["at"] = time.time() - FEED_TTL_S + 5  # retry in 5 s


def _refresh_in_background() -> None:
    try:
        _refresh_or_keep()
    except HTTPException:
        pass  # the next request finds the snapshot too old and reports it
    finally:
        _lock.release()


def snapshot() -> dict:
    """The current state of the network. One caller refreshes it; nobody else waits for the agency."""
    s, age = _feed, time.time() - _feed["at"]
    if "trips" in s:
        if age < FEED_TTL_S:
            return s
        if age < SERVE_WHILE_REFRESHING_S:
            if _lock.acquire(blocking=False):
                threading.Thread(target=_refresh_in_background, daemon=True).start()
            return s
    # Nothing recent enough to show. The timeout covers a refresh that was frozen with its serverless instance.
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
            "minutes_overdue": round((s["now"] - t["sched_start"]) / 60)} for t in s["trips"] if t["status"] == "likely_ghost"]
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


def timetable(si: int, rids: list[int], now: float, skip: set, n: int = 3) -> list[dict]:
    """The next n scheduled departures of a route from a stop, for when nothing is live yet."""
    out, today = [], dt.datetime.fromtimestamp(now, nc.TZ).date()
    mine = np.isin(PACK.trip_route, rids)
    for back in (-1, 0, 1, 2, 3):  # yesterday's service day runs past midnight; some routes skip weekends
        day = (today + dt.timedelta(days=back)).strftime("%Y%m%d")
        ix, o = np.nonzero(mine & PACK.services(day)[PACK.trip_svc])[0], nc.origin(day)
        for pr in np.unique(PACK.trip_prof[ix]):
            pa = PACK.prof_pat[pr]
            for at in np.nonzero(PACK.pat_stop[PACK.pat_end[pa]:PACK.pat_end[pa + 1] - 1] == si)[0]:  # the last stop is no departure
                off = int(PACK.prof_off[PACK.prof_end[pr] + at])
                for i in ix[PACK.trip_prof[ix] == pr]:
                    when = o + int(PACK.trip_start[i]) + off
                    if when > now and (TRIP_IDS[i], day) not in skip:
                        out.append({"time": when, "headsign": PACK.meta["heads"][PACK.trip_head[i]]})
        if len(out) >= n:
            break
    return sorted(out, key=lambda x: x["time"])[:n]


@app.get("/api/arrivals")
def arrivals(stop_id: str = Query(..., max_length=20), horizon_min: int = Query(60, ge=5, le=120), route: str | None = Query(None, max_length=60)):
    si = PACK.stop_index.get(stop_id)
    if si is None:
        raise HTTPException(404, "unknown stop")
    rids = route_ids(route) if route else None
    s = snapshot()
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
                        "report_ts": t["bus"]["ts"] if t["bus"] else None})
    out.sort(key=lambda a: a["ours"] or a["official"])
    extra = {}
    if route:
        # trips the feed already covers are either listed above or known not to be coming
        shown = {a["trip"] for a in out}
        skip = {(t["trip"], t["start_date"]) for t in s["trips"] if t["trip"] in shown or t["status"] in ("ended", "canceled", "likely_ghost")}
        extra = {"route": PACK.meta["route_names"][rids[0]], "scheduled": timetable(si, rids, now, skip)}
    return cached({**meta(s), "server_time": int(now), "stop_id": stop_id, "stop": NAMES[si], **extra, "arrivals": out[:25]})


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


# ---------------------------------------------------------------- health
@app.get("/api/health")
def health():
    checks, s = {}, None
    try:
        s = snapshot()
        m = meta(s)
        checks["feed"] = {"ok": not m["stale"], "age_s": m["feed_age_s"]}
        un = s["unmatched"] / max(1, len(s["trips"]))
        checks["schedule"] = {"ok": un < 0.02, "unmatched_trips_pct": round(100 * un, 2)}  # rises when the agency publishes a new schedule
    except HTTPException as e:
        checks["feed"] = {"ok": False, "error": e.detail}
    try:
        checks["engine"] = {"ok": db().stats()["segments"] > 0}
    except Exception as e:
        checks["engine"] = {"ok": False, "error": str(e)}
    ok = all(c["ok"] for c in checks.values())
    with _mlock:
        reqs = {p: sum(h[:-1]) for p, h in _hist.items()}
        tot = {k[0]: 0.0 for k in _count}
        for k, v in _count.items():
            tot[k[0]] += v
    body = {"ok": ok, "checks": checks, "model": MODEL["info"], "refresh_ms": s and s["refresh_ms"],
            "reports_last_poll": s and len(s["vehicles"]), "duplicates_last_poll": s and s["duplicates"],
            "instance": {"id": INSTANCE, "uptime_s": round(time.time() - STARTED), "requests": reqs, "totals": tot},
            "version": os.environ.get("VERCEL_GIT_COMMIT_SHA", "")[:7] or os.environ.get("VERCEL_DEPLOYMENT_ID", "local")}
    return JSONResponse(body, 200 if ok else 503, headers={"Cache-Control": "no-store"})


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
            os.environ.setdefault("GHOSTDB_LIB", str(ROOT / "engine" / "libghostdb.so"))
            from _ghostdb import GhostDB  # after GHOSTDB_LIB is set
            tmp = Path(os.environ.get("GHOSTDB_TMP", "/tmp")) / f"ghostdb-{os.getpid()}"
            if not (tmp / "ghostdb").exists():
                part = tmp.with_suffix(".part")  # unpack aside, then rename: never open a half-written snapshot
                with tarfile.open(ROOT / "data" / "ghostdb.tar") as tf:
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
