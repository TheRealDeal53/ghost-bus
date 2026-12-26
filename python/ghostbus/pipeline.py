"""Snapshot processing shared by the Kafka consumer and the direct/replay mode:
GTFS-rt -> enriched position rows (derived speed, delay) -> GhostDB, plus trip
tracking for ghost detection."""
from __future__ import annotations

import datetime as dt
import math
import time
from dataclasses import dataclass

from .db import GhostDB
from .geo import haversine_m
from .ghosts import GhostTracker
from .gtfs_static import GTFS
from .nowcast import plausible
from .realtime import TripPred, VehiclePos, parse_trip_updates, parse_vehicle_positions
from .store import Store


@dataclass
class _Fix:
    ts: int
    lat: float
    lon: float
    speed: float | None
    trip: str


class Pipeline:
    def __init__(self, db: GhostDB, gtfs: GTFS, store: Store, checkpoint_every_s: int = 600, predictor=None):
        self.db, self.gtfs, self.store = db, gtfs, store
        self.predictor = predictor
        self.last_header_ts = 0
        self.tracker = GhostTracker(gtfs, store)
        self.latest_tu: dict[str, TripPred] = {}
        self.last_fix: dict[str, _Fix] = {}
        for r in store.q("SELECT vehicle, ts, lat, lon, speed, trip_id FROM vehicle_last WHERE lat IS NOT NULL"):
            self.last_fix[r["vehicle"]] = _Fix(r["ts"], r["lat"], r["lon"], r["speed"], r["trip_id"])
        self._recover_from_db()
        self.checkpoint_every_s = checkpoint_every_s
        self._last_checkpoint = time.time()
        self.rows_written = 0
        self.dupes = 0
        self.no_fix = 0

    def _recover_from_db(self) -> None:
        """The table itself says what is already stored. vehicle_last is written after the rows,
        so a crash in between leaves it behind; trusting it alone would store a redelivered
        snapshot twice."""
        for veh, ts in self.db.query("SELECT vehicle, max(ts) FROM positions GROUP BY vehicle").rows:
            f = self.last_fix.get(veh)
            if f is not None and f.ts * 1000 >= ts:
                continue
            q = str(veh).replace("'", "''")
            lat, lon, speed, trip = self.db.query(
                f"SELECT lat, lon, speed, trip FROM positions WHERE vehicle = '{q}' AND ts = {ts} LIMIT 1").rows[0]
            self.last_fix[veh] = _Fix(ts // 1000, lat, lon, None if speed is None or speed != speed else speed, trip)

    # ------------------------------------------------------------------ signal processing
    def _speed(self, v: VehiclePos) -> float | None:
        """Speed from consecutive fixes: reject GPS jumps, then EMA-smooth."""
        if v.speed is not None and v.speed > 0:
            return float(v.speed)
        prev = self.last_fix.get(v.vehicle)
        if prev is None or prev.trip != v.trip_id:
            return None
        dt_s = v.ts - prev.ts
        if dt_s < 5 or dt_s > 300:
            return None
        inst = float(haversine_m(prev.lat, prev.lon, v.lat, v.lon)) / dt_s
        if inst > 35.0:  # > 126 km/h: GPS glitch
            return prev.speed
        return inst if prev.speed is None else 0.6 * inst + 0.4 * prev.speed

    def _delay(self, v: VehiclePos) -> int | None:
        tp = self.latest_tu.get(v.trip_id)
        if tp is None or not tp.stops:
            return None
        if v.stop_seq is not None:
            best = None
            for s in tp.stops:
                if s.delay is not None and s.seq >= v.stop_seq:
                    best = s.delay
                    break
            if best is not None:
                return best
        for s in tp.stops:
            if s.delay is not None:
                return s.delay
        return None

    # ------------------------------------------------------------------ handlers
    def on_trip_updates(self, data: bytes) -> int:
        header_ts, preds = parse_trip_updates(data)
        for p in preds:
            self.latest_tu[p.trip_id] = p
        self.tracker.on_predictions(header_ts, preds)
        return header_ts

    def on_vehicle_positions(self, data: bytes) -> list[dict]:
        header_ts, vps = parse_vehicle_positions(data)
        self.last_header_ts = header_ts
        rows = []
        for v in vps:
            if not plausible(v.lat, v.lon):
                self.no_fix += 1  # the feed reports 0,0 (and sometimes NaN) for vehicles without a GPS fix
                continue
            prev = self.last_fix.get(v.vehicle)
            if prev is not None and v.ts <= prev.ts:
                self.dupes += 1  # vehicle has not reported since the last poll
                continue
            sp = self._speed(v)
            if sp is not None:
                sp = round(sp, 2)  # 1 cm/s: real precision of a 30 s GPS difference; keeps the column compressible
            rows.append({"ts_ms": v.ts * 1000, "vehicle": v.vehicle, "route": v.route_id, "trip": v.trip_id,
                         "lat": v.lat, "lon": v.lon, "speed": sp, "bearing": v.bearing,
                         "delay": self._delay(v), "stop_seq": v.stop_seq})
            self.last_fix[v.vehicle] = _Fix(v.ts, v.lat, v.lon, sp, v.trip_id)
            if self.predictor is not None and v.trip_id:
                self.predictor.observe(v)
        self.db.append(rows)
        self.rows_written += len(rows)
        self.tracker.on_positions(header_ts, vps)
        with self.store.conn() as c:
            c.executemany("INSERT OR REPLACE INTO vehicle_last VALUES (?,?,?,?,?,?)",
                          [(k, f.ts, f.trip, f.lat, f.lon, f.speed) for k, f in self.last_fix.items()])
        self.tracker.evaluate(header_ts)
        if time.time() - self._last_checkpoint > self.checkpoint_every_s:
            self.db.checkpoint()
            self._last_checkpoint = time.time()
        return rows

    def on_snapshot(self, vp: bytes, tu: bytes) -> int:
        self.on_trip_updates(tu)
        return len(self.on_vehicle_positions(vp))
