"""Ghost Bus Live: serverless API (Vercel Python, FastAPI).

Live endpoints read King County Metro's public GTFS-realtime feeds on demand and
classify every trip the official feed is predicting right now:

  tracked       a bus is reporting GPS on this trip
  upcoming      not due to start yet (start + 10 min grace not reached)
  late_start    its assigned bus is still finishing an earlier trip
  likely_ghost  past start + 10 min, still predicted to riders, no bus reporting on it
                and its assigned bus is not running anything else
  canceled      the agency marked it CANCELED

Feeds are cached for 20 s per instance and responses carry CDN cache headers, so the
agency's feed is fetched a few times a minute at most, whatever the traffic.

/api/query runs GhostQL on the archived positions with the project's C++20 engine
(libghostdb.so, loaded through its C API) inside this function.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from google.transit import gtfs_realtime_pb2 as rt
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # for the vendored _ghostdb client
TZ = ZoneInfo("America/Los_Angeles")
VP_URL = "https://s3.amazonaws.com/kcm-alerts-realtime-prod/vehiclepositions.pb"
TU_URL = "https://s3.amazonaws.com/kcm-alerts-realtime-prod/tripupdates.pb"
FEED_TTL_S = 20
STALE_FEED_S = 90
GRACE_S = 600          # same rules as the batch ghost-trip analysis in the repo
BUSY_ELSEWHERE_S = 600
CANCELED = rt.TripDescriptor.CANCELED
SKIPPED = rt.TripUpdate.StopTimeUpdate.SKIPPED

app = FastAPI(title="Ghost Bus Live")
SCHED = json.loads((ROOT / "data" / "schedule.json").read_text())
STOPS = SCHED["stops"]
_lock = threading.Lock()
_feed: dict = {"at": 0.0}
_origin_cache: dict[str, int] = {}


def cached(payload, s_maxage: int = FEED_TTL_S) -> JSONResponse:
    return JSONResponse(payload, headers={"Cache-Control": f"public, s-maxage={s_maxage}, stale-while-revalidate=40"})


def origin(yyyymmdd: str) -> int:
    """GTFS times count from noon minus 12 h on the service day (correct across DST)."""
    o = _origin_cache.get(yyyymmdd)
    if o is None:
        d = dt.datetime.strptime(yyyymmdd, "%Y%m%d").replace(hour=12, tzinfo=TZ)
        o = _origin_cache[yyyymmdd] = int(d.timestamp()) - 43200
    return o


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ghostbus-live/1.0"})
    with urllib.request.urlopen(req, timeout=12) as r:
        return r.read()


def snapshot() -> dict:
    """Parsed live state, refreshed at most every FEED_TTL_S per warm instance."""
    with _lock:
        if time.time() - _feed["at"] < FEED_TTL_S and "trips" in _feed:
            return _feed
        vp, tu = rt.FeedMessage(), rt.FeedMessage()
        vp.ParseFromString(_fetch(VP_URL))
        tu.ParseFromString(_fetch(TU_URL))
        now = int(time.time())
        vehicles, on_trip = {}, {}
        for e in vp.entity:
            if not e.HasField("vehicle"):
                continue
            v = e.vehicle
            if v.position.latitude == 0 and v.position.longitude == 0:
                continue  # no GPS fix
            vid = v.vehicle.id or e.id
            rec = {"id": vid, "lat": round(v.position.latitude, 5), "lon": round(v.position.longitude, 5),
                   "trip": v.trip.trip_id or None, "start_date": v.trip.start_date or None,
                   "route": v.trip.route_id or None, "ts": int(v.timestamp or vp.header.timestamp)}
            vehicles[vid] = rec
            if rec["trip"]:
                on_trip[(rec["trip"], rec["start_date"])] = rec
        trips = []
        for e in tu.entity:
            if not e.HasField("trip_update"):
                continue
            t = e.trip_update
            tid, sd = t.trip.trip_id, t.trip.start_date
            info = SCHED["trips"].get(tid)
            route = t.trip.route_id or (info[0] if info else "")
            sched_start = sched_end = None
            if info and sd:
                sched_start, sched_end = origin(sd) + info[3], origin(sd) + info[4]
            stops, delay = [], None
            for s in t.stop_time_update:
                ev = s.arrival if s.HasField("arrival") else (s.departure if s.HasField("departure") else None)
                if ev is None or s.schedule_relationship == SKIPPED:
                    continue
                if delay is None and ev.HasField("delay"):
                    delay = int(ev.delay)
                if ev.HasField("time") and ev.time:
                    stops.append((s.stop_id, int(ev.time)))
            veh_id = t.vehicle.id or None
            bus = on_trip.get((tid, sd)) or on_trip.get((tid, None))
            assigned = vehicles.get(veh_id) if veh_id else None
            busy_elsewhere = (assigned is not None and assigned["trip"] and assigned["trip"] != tid
                              and now - assigned["ts"] < BUSY_ELSEWHERE_S)
            if t.trip.schedule_relationship == CANCELED:
                status = "canceled"
            elif bus is not None:
                status = "tracked"
            elif sched_start is None or now < sched_start + GRACE_S:
                status = "upcoming"
            elif busy_elsewhere:
                status = "late_start"
            elif now <= sched_end + 300:
                status = "likely_ghost"
            else:
                status = "ended"
            trips.append({"trip": tid, "route_id": route, "route": SCHED["routes"].get(route, route),
                          "headsign": info[1] if info else "", "status": status, "delay_s": delay,
                          "sched_start": sched_start, "sched_end": sched_end, "vehicle": veh_id,
                          "bus": bus, "stops": stops})
        _feed.clear()
        _feed.update({"at": time.time(), "feed_ts": int(vp.header.timestamp), "trips": trips, "vehicles": vehicles})
        return _feed


def feed_meta(s: dict) -> dict:
    age = int(time.time()) - s["feed_ts"]
    return {"feed_time": s["feed_ts"], "feed_age_s": age, "stale": age > STALE_FEED_S}


@app.get("/api/summary")
def summary():
    s = snapshot()
    by = {}
    for t in s["trips"]:
        by[t["status"]] = by.get(t["status"], 0) + 1
    ghosts = [t for t in s["trips"] if t["status"] == "likely_ghost"]
    late = [t for t in s["trips"] if t["status"] == "tracked" and (t["delay_s"] or 0) >= 600]
    delay_of = {t["bus"]["id"]: t["delay_s"] for t in s["trips"] if t["bus"]}
    vehicles = [[v["lat"], v["lon"], SCHED["routes"].get(v["route"], v["route"] or ""), delay_of.get(v["id"])]
                for v in s["vehicles"].values()]
    return cached({**feed_meta(s), "buses_reporting": len(s["vehicles"]), "trips_predicted": len(s["trips"]),
                   "by_status": by, "likely_ghosts": len(ghosts),
                   "ghost_routes": len({t["route"] for t in ghosts}), "late_10min": len(late),
                   "vehicles": vehicles})


@app.get("/api/ghosts")
def ghosts():
    s = snapshot()
    out = [{"route": t["route"], "headsign": t["headsign"], "trip": t["trip"],
            "sched_start": t["sched_start"], "minutes_overdue": round((time.time() - t["sched_start"]) / 60)}
           for t in s["trips"] if t["status"] == "likely_ghost"]
    out.sort(key=lambda g: (g["route"], g["sched_start"]))
    return cached({**feed_meta(s), "ghosts": out})


@app.get("/api/late")
def late(min_minutes: int = Query(10, ge=1, le=120)):
    s = snapshot()
    out = [{"route": t["route"], "headsign": t["headsign"], "vehicle": t["bus"]["id"], "delay_min": round(t["delay_s"] / 60),
            "report_age_s": int(time.time()) - t["bus"]["ts"]}
           for t in s["trips"] if t["status"] == "tracked" and (t["delay_s"] or 0) >= min_minutes * 60
           and t["delay_s"] < 3 * 3600]
    out.sort(key=lambda x: -x["delay_min"])
    return cached({**feed_meta(s), "late": out[:30]})


@app.get("/api/stops")
def stops(q: str = Query(..., min_length=2, max_length=80)):
    ql = q.lower().replace(" and ", " & ")
    hits = [{"stop_id": sid, "name": v[0]} for sid, v in STOPS.items() if ql in v[0].lower() or sid == q][:12]
    return cached(hits, s_maxage=86400)


@app.get("/api/arrivals")
def arrivals(stop_id: str = Query(..., max_length=20), horizon_min: int = Query(60, ge=5, le=120)):
    if stop_id not in STOPS:
        raise HTTPException(404, "unknown stop")
    s = snapshot()
    now = int(time.time())
    out = []
    for t in s["trips"]:
        if t["status"] == "ended":
            continue
        eta = next((ts for sid, ts in t["stops"] if sid == stop_id), None)
        if eta is None or eta < now - 60 or eta > now + horizon_min * 60:
            continue
        bus = t["bus"]
        out.append({"route": t["route"], "headsign": t["headsign"], "status": t["status"],
                    "minutes": round((eta - now) / 60, 1), "delay_min": None if t["delay_s"] is None else round(t["delay_s"] / 60),
                    "bus_report_age_s": None if bus is None else now - bus["ts"]})
    out.sort(key=lambda a: a["minutes"])
    name, lat, lon = STOPS[stop_id]
    return cached({**feed_meta(s), "stop_id": stop_id, "stop": name, "arrivals": out[:20]})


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
            from _ghostdb import GhostDB  # noqa: E402  (after GHOSTDB_LIB is set)
            dst = Path("/tmp/ghostdb")
            if not dst.exists():
                import tarfile
                with tarfile.open(ROOT / "data" / "ghostdb.tar") as tf:
                    tf.extractall("/tmp", filter="data")
            _db = GhostDB(str(dst))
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
    from _ghostdb import GhostDBError
    t0 = time.perf_counter()
    try:
        d = db()
        with _db_lock:
            if sql.lower().startswith("explain"):
                return {"plan": d.explain(sql[len("explain"):].strip())}
            r = d.query(sql)
    except GhostDBError as e:
        raise HTTPException(400, str(e))
    rows = [[None if (isinstance(x, float) and x != x) else x for x in row] for row in r.rows[:500]]
    return {"columns": r.columns, "rows": rows, "row_count": len(r.rows), "truncated": len(r.rows) > 500,
            "stats": r.stats, "wall_ms": round((time.perf_counter() - t0) * 1000, 2)}


@app.get("/api/archive")
def archive():
    s = db().stats()
    out = {k: s[k] for k in ("rows", "blocks", "segments") if k in s}
    out["encoded_bytes"] = sum(s["column_bytes"].values())
    out["routes"] = SCHED["routes"]  # route ids in the archive -> rider-facing names
    return cached(out, s_maxage=3600)

