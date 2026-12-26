"""Rider-facing service: ingest + prediction + explanations behind an HTTP API.

One process owns the GhostDB directory (the engine is single-writer). It
consumes snapshots (live polling, Kafka, or archive replay), keeps the
Predictor's per-trip Kalman state current, and serves:

  GET  /                          rider web page
  GET  /stops?q=                  stop search
  GET  /arrivals?stop_id=         predicted arrivals with official ETA, our ETA, cause
  GET  /trips/{trip_id}           full downstream prediction + explanation
  GET  /explain/{trip_id}         delay explanation
  GET  /late?min_delay_s=&route=  buses running late right now
  GET  /ghosts?date=              ghost trips + daily summary
  GET  /incidents?active=1        camera incidents
  POST /query  {"sql": ...}       read-only GhostQL
  GET  /stats                     storage + ingest stats
"""
from __future__ import annotations

import argparse
import logging
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from . import DATA
from .db import GhostDB, GhostDBError
from .explain import Explainer
from .gtfs_static import GTFS
from .pipeline import Pipeline
from .predict import Predictor
from .store import Store

log = logging.getLogger("ghostbus.service")

STALE_FEED_S = 90  # feed header older than this (wall clock) = stale: say so instead of serving old ETAs


class State:
    def __init__(self, db_path: str, model_path: str | None):
        self.gtfs = GTFS()
        self.store = Store()
        self.db = GhostDB(db_path)
        residual = None
        if model_path and Path(model_path).exists():
            from .forecast import load_residual

            residual = load_residual(model_path)
        self.predictor = Predictor(self.gtfs, incidents=self._incidents, residual=residual)
        self.pipeline = Pipeline(self.db, self.gtfs, self.store, predictor=self.predictor)
        self.explainer = Explainer(self.db, self.store, self.gtfs)
        self.lock = threading.RLock()
        self.source = "live"
        self.snapshots = 0
        self.last_error = None
        self._expl_cache: dict[str, tuple[float, dict]] = {}
        stops = self.gtfs.stops
        self._stop_names = [(sid, str(n).lower()) for sid, n in zip(stops.index, stops.stop_name)]

    def _incidents(self, now):
        return self.store.q("SELECT id, camera_id, kind, lat, lon, start_ts, end_ts, confidence FROM incidents "
                            "WHERE start_ts <= ? AND end_ts >= ?", (now, now - 600))

    def explain(self, trip_id: str, now: int) -> dict:
        hit = self._expl_cache.get(trip_id)
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        e = self.explainer.explain_trip(trip_id, now)
        self._expl_cache[trip_id] = (time.time(), e)
        return e

    def now(self) -> int:
        return int(self.pipeline.last_header_ts or time.time())

    def feed_status(self, wall: float | None = None) -> dict:
        """Live sources are judged against the wall clock; a replay runs on feed time."""
        h = self.pipeline.last_header_ts
        if self.source == "replay":
            return {"source": "replay", "feed_time": h, "feed_age_s": 0, "stale": False}
        age = None if not h else int((wall or time.time()) - h)
        return {"source": self.source, "feed_time": h, "feed_age_s": age,
                "stale": age is None or age > STALE_FEED_S}


def ingest_loop(st: State, source: str, bootstrap: str, speed: float, stop: threading.Event):
    from .ingest import metrics, snapshots, store_snapshot

    if source == "kafka":
        from kafka import KafkaConsumer

        from .ingest import TOPIC_TU, TOPIC_VP, Pairer, metrics

        c = KafkaConsumer(TOPIC_VP, TOPIC_TU, bootstrap_servers=bootstrap, group_id="ghostbus-api",
                          auto_offset_reset="latest", max_partition_fetch_bytes=16 << 20)
        pairs = Pairer()
        while not stop.is_set():
            for msgs in c.poll(timeout_ms=1000).values():
                for m in msgs:
                    pairs.add(m.key, "vp" if m.topic == TOPIC_VP else "tu", m.value)
            with st.lock:
                st.snapshots += pairs.store_ready(st.pipeline, metrics())
        return
    for t, vp, tu in snapshots(source == "replay", 30.0, speed):
        if stop.is_set():
            break
        try:
            with st.lock:
                store_snapshot(st.pipeline, metrics(), str(t).encode(), {"vp": vp, "tu": tu})
                st.snapshots += 1
        except Exception as e:  # keep serving even if one snapshot is bad
            st.last_error = repr(e)
            log.exception("snapshot failed")


class QueryBody(BaseModel):
    sql: str


def create_app(st: State) -> FastAPI:
    app = FastAPI(title="Ghost Bus", description="Is the bus the app shows actually coming?")

    @app.get("/health")
    def health():
        return {"ok": True, "snapshots": st.snapshots, "error": st.last_error, **st.feed_status()}

    @app.get("/metrics", include_in_schema=False)
    def prometheus():
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        from .ingest import metrics
        metrics()
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/stops")
    def stops(q: str, limit: int = 10):
        ql = q.lower()
        hits = [sid for sid, name in st._stop_names if ql in name or sid == q][:limit]
        s = st.gtfs.stops.loc[hits]
        return [{"stop_id": i, "name": r.stop_name, "lat": r.stop_lat, "lon": r.stop_lon} for i, r in s.iterrows()]

    @app.get("/arrivals")
    def arrivals(stop_id: str, horizon_min: int = 60, limit: int = 15):
        now = st.now()
        feed = st.feed_status()
        out = []
        with st.lock:
            ghosts = {g["trip_id"] for g in st.store.q("SELECT trip_id FROM ghosts WHERE kind='ghost'")}
            for trip_id, tp in st.pipeline.latest_tu.items():
                if tp.canceled:
                    continue
                sp = next((s for s in tp.stops if s.stop_id == stop_id and s.arr), None)
                if sp is None or sp.arr < now - 60 or sp.arr > now + horizon_min * 60:
                    continue
                ours, sigma, source = None, None, "official"
                p = st.predictor.predict_trip(trip_id, now)
                if p is not None:
                    hit = [j for j, s in enumerate(p["stop_seq"]) if int(s) == sp.seq]
                    if hit:
                        ours, sigma, source = float(p["eta"][hit[0]]), float(p["sigma"][hit[0]]), "ghostbus"
                sched = st.gtfs.schedule(trip_id)
                out.append({"trip_id": trip_id, "route": st.explainer.route_name(tp.route_id),
                            "headsign": sched.headsign if sched else "", "official_eta": sp.arr,
                            "eta": ours if ours is not None else sp.arr, "eta_sigma_s": sigma, "source": source,
                            "likely_ghost": trip_id in ghosts, "live": p is not None})
        out.sort(key=lambda a: a["eta"])
        out = out[:limit]
        for a in out:
            if a["live"] or a["likely_ghost"]:
                a["why"] = st.explain(a["trip_id"], now).get("summary")
            a["minutes"] = round((a["eta"] - now) / 60, 1)
            if feed["stale"]:
                # never present old estimates as live: the feed stopped updating
                a["stale"], a["source"] = True, "stale_feed"
        return {"stop_id": stop_id, "stop": str(st.gtfs.stops.stop_name.get(stop_id, "")), "now": now,
                "feed": feed, "arrivals": out}

    @app.get("/trips/{trip_id}")
    def trip(trip_id: str):
        now = st.now()
        with st.lock:
            p = st.predictor.predict_trip(trip_id, now)
            tp = st.pipeline.latest_tu.get(trip_id)
        res = {"trip_id": trip_id, "explanation": st.explain(trip_id, now)}
        if p is not None:
            off = {s.seq: s.arr for s in tp.stops} if tp else {}
            res["lateness_s"] = round(float(p["lateness"]))
            res["trend_s_per_min"] = round(float(p["trend"]) * 60, 1)
            res["stops"] = [{"stop_seq": int(q), "stop_id": str(sid), "eta": float(e), "sigma_s": round(float(sg)),
                             "official_eta": off.get(int(q)), "incident_delay_s": float(inc)}
                            for q, sid, e, sg, inc in zip(p["stop_seq"], p["stop_id"], p["eta"], p["sigma"], p["incident_s"])]
        return res

    @app.get("/explain/{trip_id}")
    def explain(trip_id: str):
        return st.explainer.explain_trip(trip_id, st.now())

    @app.get("/late")
    def late(min_delay_s: int = 300, route: str | None = None, limit: int = 20):
        rows = st.explainer.late_buses(min_delay_s, now=st.now(), limit=200 if route else limit)
        if route:
            ids = set(st.explainer.route_ids(route))
            rows = [r for r in rows if r["route_id"] in ids][:limit]
        return rows

    @app.get("/ghosts")
    def ghosts(date: str | None = None, route: str | None = None):
        date = date or time.strftime("%Y%m%d", time.localtime(st.now()))
        rows = st.store.q("SELECT * FROM ghosts WHERE service_date=? AND kind='ghost' ORDER BY sched_start", (date,))
        if route:
            ids = set(st.explainer.route_ids(route))
            rows = [r for r in rows if r["route_id"] in ids]
        for r in rows:
            r["route"] = st.explainer.route_name(r["route_id"])
        return {"date": date, "summary": st.pipeline.tracker.summary(date), "ghosts": rows}

    @app.get("/incidents")
    def incidents(active: bool = True):
        now = st.now()
        sql = "SELECT * FROM incidents" + (" WHERE end_ts >= ?" if active else "") + " ORDER BY start_ts DESC LIMIT 100"
        return st.store.q(sql, (now - 600,) if active else ())

    @app.post("/query")
    def query(body: QueryBody):
        try:
            r = st.db.query(body.sql)
        except GhostDBError as e:
            raise HTTPException(400, str(e))
        return {"columns": r.columns, "rows": r.rows[:1000], "stats": r.stats}

    @app.get("/stats")
    def stats():
        return {"db": st.db.stats(), "snapshots": st.snapshots, "rows_written": st.pipeline.rows_written,
                "active_trips": len(st.predictor.trips)}

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (Path(__file__).parent / "web" / "index.html").read_text()

    return app


def main(argv=None) -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=["live", "kafka", "replay"], default="live")
    ap.add_argument("--bootstrap", default="localhost:9092")
    ap.add_argument("--speed", type=float, default=0.0, help="replay speed-up (0 = as fast as possible)")
    ap.add_argument("--db", default=str(DATA / "ghostdb"))
    ap.add_argument("--model", default=str(DATA / "models" / "residual.onnx"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args(argv)
    st = State(a.db, a.model)
    st.source = a.source
    stop = threading.Event()
    threading.Thread(target=ingest_loop, args=(st, a.source, a.bootstrap, a.speed, stop), daemon=True).start()
    try:
        uvicorn.run(create_app(st), host=a.host, port=a.port, log_level="warning")
    finally:
        stop.set()
        st.db.checkpoint()


if __name__ == "__main__":
    main()
