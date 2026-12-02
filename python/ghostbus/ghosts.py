"""Ghost-trip detection.

A trip is a *ghost* when the official feed keeps predicting it (riders see an
arrival time in their app) after its scheduled start + grace period, yet no
vehicle ever reports a position on it and its assigned vehicle is not running
anything else. Trips whose assigned bus is still finishing a previous trip are
`late_start`, not ghosts; trips the agency marks CANCELED are announced
cancellations, also not ghosts. A ghost is *confirmed* once its scheduled end
passes with still no position.
"""
from __future__ import annotations

import datetime as dt

from .gtfs_static import GTFS
from .realtime import TripPred, VehiclePos
from .store import Store

GRACE_S = 10 * 60
CONFIRM_AFTER_END_S = 5 * 60
VEHICLE_ACTIVE_S = 10 * 60


class GhostTracker:
    def __init__(self, gtfs: GTFS, store: Store):
        self.gtfs, self.store = gtfs, store
        self._origin_cache: dict[str, float] = {}

    def _origin(self, service_date: str) -> float:
        o = self._origin_cache.get(service_date)
        if o is None:
            d = dt.datetime.strptime(service_date, "%Y%m%d").date()
            o = self._origin_cache[service_date] = GTFS.service_day_origin(d)
        return o

    def _sched(self, p: TripPred) -> tuple[int | None, int | None]:
        if p.trip_id in self.gtfs.trip_start and p.start_date:
            o = self._origin(p.start_date)
            return int(o + self.gtfs.trip_start[p.trip_id]), int(o + self.gtfs.trip_end[p.trip_id])
        arrs = [s.arr - (s.delay or 0) for s in p.stops if s.arr]
        return (min(arrs), max(arrs)) if arrs else (None, None)

    def on_predictions(self, ts: int, preds: list[TripPred]) -> None:
        rows = []
        for p in preds:
            if not p.start_date:
                continue
            s, e = self._sched(p)
            rows.append((p.start_date, p.trip_id, p.route_id, p.vehicle, ts, ts, int(p.canceled), s, e))
        with self.store.conn() as c:
            c.executemany("""
              INSERT INTO trip_pred VALUES (?,?,?,?,?,?,?,?,?)
              ON CONFLICT(service_date, trip_id) DO UPDATE SET
                last_pred_ts=excluded.last_pred_ts, vehicle=excluded.vehicle,
                canceled=MAX(trip_pred.canceled, excluded.canceled)""", rows)

    def on_positions(self, ts: int, vps: list[VehiclePos]) -> None:
        rows = [(v.start_date, v.trip_id, v.vehicle, v.ts, v.ts) for v in vps if v.trip_id and v.start_date]
        with self.store.conn() as c:
            # which trip each vehicle is on right now (to tell late starts from ghosts)
            c.executemany("""
              INSERT INTO vehicle_last (vehicle, ts, trip_id) VALUES (?,?,?)
              ON CONFLICT(vehicle) DO UPDATE SET ts=MAX(vehicle_last.ts, excluded.ts),
                trip_id=CASE WHEN excluded.ts >= vehicle_last.ts THEN excluded.trip_id ELSE vehicle_last.trip_id END""",
                          [(v.vehicle, v.ts, v.trip_id) for v in vps])
            c.executemany("""
              INSERT INTO trip_obs VALUES (?,?,?,?,?,1)
              ON CONFLICT(service_date, trip_id) DO UPDATE SET
                last_vp_ts=MAX(trip_obs.last_vp_ts, excluded.last_vp_ts), n=trip_obs.n+1""", rows)
            # a ghost that later shows up was really just very late
            c.execute("""
              UPDATE ghosts SET kind='late_appeared', resolved_ts=?
              WHERE kind IN ('ghost','late_start') AND confirmed=0 AND EXISTS (
                SELECT 1 FROM trip_obs o WHERE o.service_date=ghosts.service_date AND o.trip_id=ghosts.trip_id)""", (ts,))

    def evaluate(self, now: int) -> list[dict]:
        """Classify overdue predicted-but-unseen trips; returns current open ghosts."""
        c = self.store.conn()
        overdue = c.execute("""
          SELECT p.* FROM trip_pred p
          LEFT JOIN trip_obs o ON o.service_date=p.service_date AND o.trip_id=p.trip_id
          WHERE o.trip_id IS NULL AND p.canceled=0 AND p.sched_start IS NOT NULL
            AND p.first_pred_ts <= p.sched_start   -- we watched it from before its start
            AND p.sched_start + ? < ? AND p.last_pred_ts >= p.sched_start + ? - 60""",
                            (GRACE_S, now, GRACE_S)).fetchall()
        with c:
            for p in overdue:
                v = c.execute("SELECT ts, trip_id FROM vehicle_last WHERE vehicle=?", (p["vehicle"],)).fetchone()
                busy_elsewhere = v is not None and v["trip_id"] != p["trip_id"] and now - v["ts"] < VEHICLE_ACTIVE_S
                kind = "late_start" if busy_elsewhere else "ghost"
                c.execute("""
                  INSERT INTO ghosts (service_date, trip_id, route_id, vehicle, kind, sched_start, sched_end, detected_ts)
                  VALUES (?,?,?,?,?,?,?,?)
                  ON CONFLICT(service_date, trip_id) DO UPDATE SET kind=CASE
                    WHEN ghosts.kind='late_start' AND excluded.kind='ghost' THEN 'ghost' ELSE ghosts.kind END""",
                          (p["service_date"], p["trip_id"], p["route_id"], p["vehicle"], kind,
                           p["sched_start"], p["sched_end"], now))
            c.execute("""UPDATE ghosts SET confirmed=1 WHERE confirmed=0 AND kind='ghost'
                         AND sched_end IS NOT NULL AND sched_end + ? < ?""", (CONFIRM_AFTER_END_S, now))
        return [dict(r) for r in c.execute(
            "SELECT * FROM ghosts WHERE kind='ghost' AND (sched_end IS NULL OR sched_end + ? >= ?)",
            (CONFIRM_AFTER_END_S, now)).fetchall()]

    def summary(self, service_date: str | None = None) -> dict:
        where, args = ("WHERE service_date=?", (service_date,)) if service_date else ("", ())
        c = self.store.conn()
        kinds = {r[0]: r[1] for r in c.execute(f"SELECT kind, count(*) FROM ghosts {where} GROUP BY kind", args)}
        confirmed = c.execute(f"SELECT count(*) FROM ghosts {where} {'AND' if where else 'WHERE'} kind='ghost' AND confirmed=1", args).fetchone()[0]
        routes = c.execute(f"SELECT count(DISTINCT route_id) FROM ghosts {where} {'AND' if where else 'WHERE'} kind='ghost'", args).fetchone()[0]
        canceled = c.execute(f"SELECT count(*) FROM trip_pred {where} {'AND' if where else 'WHERE'} canceled=1", args).fetchone()[0]
        predicted = c.execute(f"SELECT count(*) FROM trip_pred {where}", args).fetchone()[0]
        return {"predicted_trips": predicted, "ghosts": kinds.get("ghost", 0), "confirmed_ghosts": confirmed,
                "ghost_routes": routes, "late_start": kinds.get("late_start", 0),
                "late_appeared": kinds.get("late_appeared", 0), "announced_cancellations": canceled}
