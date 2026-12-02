"""Delay explanations: why is this bus late (or missing)?

Evidence is gathered from GhostDB (position/lateness history, other buses on
the route), the side store (ghost trips, camera incidents) and the schedule:

  missing_trip   the trip is a detected ghost: predicted, never reported
  crash / blocked_lane / stalled_vehicle
                 a camera incident on this trip's path, ahead of or at the bus
  congestion     camera congestion on the path, or the bus crawling (< 2 m/s)
                 while its lateness grows
  bunching       the bus ahead on the same route/direction is far closer than
                 the scheduled headway (the classic bus-bunching spiral)
  late_start     the lateness was already there at the start of the trip
"""
from __future__ import annotations

import time

import numpy as np

from .db import GhostDB
from .gtfs_static import GTFS
from .store import Store

PLAIN = {
    "missing_trip": "No bus has reported on this trip; it is probably not running even though apps may still show it.",
    "blocked_bus_lane": "A vehicle is blocking the bus lane on this route ahead (traffic camera).",
    "stalled_vehicle": "A stalled vehicle is blocking traffic on this route (traffic camera).",
    "congestion": "Heavy traffic on this route is slowing the bus.",
    "bunching": "This bus is bunched behind another bus on the same route, so it is picking up extra riders and falling further behind.",
    "late_start": "This trip started late, likely because the bus ran late on its previous trip.",
    "on_time": "This bus is running about on time.",
}


MAX_PLAUSIBLE_DELAY_S = 90 * 60  # larger feed delays are stale/erroneous trip assignments


class Explainer:
    def __init__(self, db: GhostDB, store: Store, gtfs: GTFS):
        self.db, self.store, self.gtfs = db, store, gtfs

    def route_name(self, route_id: str) -> str:
        return str(self.gtfs.route_name.get(route_id, route_id))

    def route_ids(self, name_or_id: str) -> list[str]:
        n = name_or_id.strip().lower()
        ids = [r for r, s in self.gtfs.route_name.items() if str(s).lower() == n or r == name_or_id]
        return ids or [name_or_id]

    def _history(self, trip_id: str, now: int, minutes: int = 30):
        r = self.db.query(f"SELECT ts, lat, lon, delay, speed, vehicle, route FROM positions WHERE trip = '{_q(trip_id)}' "
                          f"AND ts BETWEEN {(now - minutes * 60) * 1000} AND {now * 1000} ORDER BY ts")
        return r.rows

    def _route_buses(self, route_id: str, now: int):
        r = self.db.query(f"SELECT vehicle, trip, ts, lat, lon, speed FROM positions WHERE route = '{_q(route_id)}' "
                          f"AND ts BETWEEN {(now - 180) * 1000} AND {now * 1000} ORDER BY ts DESC")
        latest = {}
        for v, trip, ts, lat, lon, sp in r.rows:
            latest.setdefault(v, (trip, ts, lat, lon, sp))
        return latest

    def _sched_headway(self, trip_id: str) -> float | None:
        t = self.gtfs.trips
        if trip_id not in t.index:
            return None
        row = t.loc[trip_id]
        same = t[(t.route_id == row.route_id) & (t.direction_id == row.direction_id) & (t.service_id == row.service_id)]
        starts = np.sort([self.gtfs.trip_start[i] for i in same.index if i in self.gtfs.trip_start])
        me = self.gtfs.trip_start.get(trip_id)
        if me is None or len(starts) < 2:
            return None
        i = int(np.searchsorted(starts, me))
        gaps = [me - starts[i - 1]] if i > 0 else []
        if i + 1 < len(starts):
            gaps.append(starts[i + 1] - me)
        gaps = [g for g in gaps if g > 0]
        return float(min(gaps)) if gaps else None

    def explain_trip(self, trip_id: str, now: int | None = None) -> dict:
        now = int(now or time.time())
        out = {"trip_id": trip_id, "at": now, "causes": []}
        sched = self.gtfs.schedule(trip_id)
        if sched is not None:
            out["route"] = self.route_name(sched.route_id)
            out["headsign"] = sched.headsign
        ghost = self.store.q("SELECT * FROM ghosts WHERE trip_id=? ORDER BY detected_ts DESC LIMIT 1", (trip_id,))
        hist = self._history(trip_id, now)
        if ghost and ghost[0]["kind"] == "ghost" and not hist:
            out["causes"].append({"cause": "missing_trip", "confidence": 0.9 if ghost[0]["confirmed"] else 0.75,
                                  "evidence": {"scheduled_start": ghost[0]["sched_start"], "detected_at": ghost[0]["detected_ts"]}})
            return self._finish(out)
        if not hist:
            out["status"] = "no recent positions"
            return self._finish(out)
        ts = np.array([h[0] for h in hist], float) / 1000
        delays = np.array([np.nan if h[3] is None else h[3] for h in hist], float)
        speeds = np.array([np.nan if h[4] is None else h[4] for h in hist], float)
        lat, lon = hist[-1][1], hist[-1][2]
        out.update(vehicle=hist[-1][5], last_report=int(ts[-1]), lat=lat, lon=lon)
        cur = delays[~np.isnan(delays)]
        lateness = float(cur[-1]) if len(cur) else None
        out["lateness_s"] = lateness
        recent = (ts >= ts[-1] - 600) & ~np.isnan(delays)
        trend = 0.0
        if recent.sum() >= 3 and np.ptp(ts[recent]) > 120:
            trend = float(np.polyfit(ts[recent], delays[recent], 1)[0] * 60)  # s of lateness per minute
        out["trend_s_per_min"] = round(trend, 1)
        crawling = bool(np.nanmean(speeds[ts >= ts[-1] - 300]) < 2.0) if np.any(~np.isnan(speeds[ts >= ts[-1] - 300])) else False

        # camera incidents on this trip's path near or ahead of the bus
        if sched is not None:
            shape = self.gtfs.shape(sched.shape_id)
            s_bus, _ = shape.project(lat, lon)
            for inc in self.store.q("SELECT * FROM incidents WHERE end_ts >= ? AND start_ts <= ?", (now - 600, now)):
                along, off = shape.project(inc["lat"], inc["lon"])
                if off > 60 or along < s_bus - 300 or along > s_bus + 4000:
                    continue
                conf = float(inc["confidence"] or 0.5) * (1.0 if along - s_bus < 1500 else 0.6)
                out["causes"].append({"cause": inc["kind"], "confidence": round(conf, 2),
                                      "evidence": {"camera": inc["camera_id"], "metres_ahead": round(along - s_bus),
                                                   "since": inc["start_ts"], "incident_id": inc["id"]}})
            # bunching: gap to the bus ahead on the same route & direction vs scheduled headway
            hw = self._sched_headway(trip_id)
            if hw:
                sched_t = lambda d: float(np.interp(d, np.maximum.accumulate(sched.stop_dist), sched.arr_sec))
                best = None
                for v, (trip, t2, la2, lo2, _) in self._route_buses(sched.route_id, now).items():
                    if v == out["vehicle"] or trip not in self.gtfs.trips.index:
                        continue
                    if int(self.gtfs.trips.loc[trip].direction_id) != sched.direction_id:
                        continue
                    a2, off2 = shape.project(la2, lo2, lo=s_bus, hi=s_bus + 6000)
                    if off2 < 80 and a2 > s_bus:
                        gap = sched_t(a2) - sched_t(s_bus)
                        if best is None or gap < best[0]:
                            best = (gap, v, a2 - s_bus)
                if best is not None:
                    out["headway_s"] = round(best[0])
                    out["scheduled_headway_s"] = round(hw)
                    if best[0] < 0.3 * hw and hw >= 300:
                        out["causes"].append({"cause": "bunching", "confidence": round(min(0.9, 1 - best[0] / hw), 2),
                                              "evidence": {"bus_ahead": best[1], "gap_m": round(best[2]), "gap_s": round(best[0]),
                                                           "scheduled_headway_s": round(hw)}})
        if crawling and trend > 10:
            out["causes"].append({"cause": "congestion", "confidence": 0.6, "evidence": {"crawling": True, "trend_s_per_min": round(trend, 1)}})
        if len(cur) and lateness is not None and lateness > 240 and float(cur[0]) > 0.7 * lateness and trend < 10:
            out["causes"].append({"cause": "late_start", "confidence": 0.5, "evidence": {"lateness_at_first_report_s": float(cur[0])}})
        if lateness is not None and abs(lateness) < 120 and not out["causes"]:
            out["causes"].append({"cause": "on_time", "confidence": 0.8, "evidence": {}})
        return self._finish(out)

    def _finish(self, out: dict) -> dict:
        out["causes"].sort(key=lambda c: -c["confidence"])
        if out["causes"]:
            top = out["causes"][0]["cause"]
            msg = PLAIN.get(top, top)
            if out.get("lateness_s") is not None and top not in ("on_time", "missing_trip"):
                msg = _late_phrase(out["lateness_s"]) + ". " + msg
            out["summary"] = msg
        elif out.get("lateness_s") is not None:
            L = out["lateness_s"]
            out["summary"] = (_late_phrase(L) + (". Running ahead of schedule." if L < 0 else
                              "; no specific cause detected (general traffic or boarding delays)."))
        else:
            out["summary"] = "No explanation available."
        return out

    def late_buses(self, min_delay_s: int = 300, minutes: int = 10, now: int | None = None, limit: int = 20) -> list[dict]:
        now = int(now or time.time())
        r = self.db.query(f"SELECT route, vehicle, trip, max(ts) AS last, max(delay) AS delay FROM positions "
                          f"WHERE ts BETWEEN {(now - minutes * 60) * 1000} AND {now * 1000} AND delay BETWEEN {int(min_delay_s)} AND {MAX_PLAUSIBLE_DELAY_S} "
                          f"GROUP BY route, vehicle, trip ORDER BY delay DESC LIMIT {int(limit)}")
        return [{"route": self.route_name(d["route"]), "route_id": d["route"], "vehicle": d["vehicle"], "trip_id": d["trip"],
                 "last_report": d["last"] // 1000, "delay_s": d["delay"]} for d in r.dicts()]


def _late_phrase(lateness_s: float) -> str:
    m = round(abs(lateness_s) / 60)
    if m == 0:
        return "On time"
    return f"About {m} min {'early' if lateness_s < 0 else 'late'}"


def _q(s: str) -> str:
    return s.replace("'", "''")
