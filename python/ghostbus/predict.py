"""Incident-aware arrival prediction.

For each active trip:
  1. Map-match every GPS fix onto the trip's shape (windowed projection so loops
     and out-and-back routes don't snap to the wrong leg; off-route fixes are
     rejected).
  2. Convert position to *lateness*  L = t - scheduled_time_at(position).
  3. Track [L, dL/dt] with a Kalman filter (state estimation + GPS smoothing).
     A bus stuck behind a crash shows dL/dt -> 1 s/s within a few fixes, so
     predictions react immediately instead of carrying the old delay forward.
  4. ETA(stop) = scheduled(stop) + L + trend * tau * (1 - exp(-h / tau))
                 + incident penalty for camera incidents between bus and stop
                 + optional learned residual correction (forecast.py).
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field

import numpy as np

from .geo import Polyline
from .gtfs_static import GTFS, TripSchedule
from .realtime import VehiclePos

TREND_TAU_S = 300.0         # trend persistence; tuned on a time split (evaluate.py --tune)
GPS_SIGMA_M = 20.0
MAX_OFFROUTE_M = 150.0
INCIDENT_PENALTY_S = {"blocked_bus_lane": 150.0, "stalled_vehicle": 90.0, "congestion": 60.0}


class LatenessKF:
    """State x = [L (s), Ldot (s/s)]; Ldot mean-reverts with time constant TREND_TAU_S."""

    def __init__(self, L0: float, q: float = 1e-6, tau: float = TREND_TAU_S):
        self.x = np.array([L0, 0.0])
        self.P = np.diag([60.0**2, 0.05**2])
        self.t: float | None = None
        self.q = q      # trend random-walk intensity ((s/s)^2 per s)
        self.tau = tau  # trend persistence (s)

    def predict(self, t: float) -> None:
        if self.t is None:
            self.t = t
            return
        dt_ = max(0.0, t - self.t)
        self.t = t
        if dt_ == 0:
            return
        a = math.exp(-dt_ / self.tau)
        F = np.array([[1.0, self.tau * (1 - a)], [0.0, a]])
        Q = self.q * np.array([[dt_**3 / 3, dt_**2 / 2], [dt_**2 / 2, dt_]])
        self.x = F @ self.x
        self.P = F @ self.P @ F.T + Q

    def update(self, z: float, r: float) -> bool:
        H = np.array([1.0, 0.0])
        S = float(H @ self.P @ H + r)
        y = z - float(self.x[0])
        if y * y / S > 25.0 and S < 600.0**2:  # 5-sigma gate: reject GPS/matching outliers
            self.P[0, 0] += y * y / 4  # but inflate so persistent change is accepted next time
            return False
        K = (self.P @ H) / S
        self.x = self.x + K * y
        self.P = (np.eye(2) - np.outer(K, H)) @ self.P
        return True


@dataclass
class TripState:
    trip_id: str
    vehicle: str
    route_id: str
    sched: TripSchedule
    shape: Polyline
    origin: float
    stop_dist: np.ndarray
    stop_time: np.ndarray  # epoch seconds (scheduled)
    s: float | None = None
    last_ts: int = 0
    kf: LatenessKF | None = None
    traj: list = field(default_factory=list)  # (ts, s)
    speed: float = 0.0
    start_date: str = ""  # service day: the same trip_id runs every day

    def sched_time_at(self, d) -> np.ndarray:
        return np.interp(d, self.stop_dist, self.stop_time)


class Predictor:
    def __init__(self, gtfs: GTFS, incidents=None, residual=None, kf_q: float = 1e-6, trend_tau: float = TREND_TAU_S,
                 keep_finished: bool = False):
        self.gtfs = gtfs
        self.keep_finished = keep_finished  # evaluation keeps retired trip states for ground truth
        self.finished: list[TripState] = []
        self.kf_q, self.trend_tau = kf_q, trend_tau
        self.incidents = incidents  # callable(now) -> list[dict(lat, lon, kind, start_ts, end_ts, id)]
        self.residual = residual    # callable(features ndarray) -> correction seconds
        self.trips: dict[str, TripState] = {}
        self._inc_proj: dict[tuple, float] = {}
        self._origin: dict[str, float] = {}

    def _origin_for(self, start_date: str) -> float:
        o = self._origin.get(start_date)
        if o is None:
            d = dt.datetime.strptime(start_date, "%Y%m%d").date()
            o = self._origin[start_date] = GTFS.service_day_origin(d)
        return o

    def _state(self, v: VehiclePos) -> TripState | None:
        st = self.trips.get(v.trip_id)
        if st is not None and (not v.start_date or st.start_date == v.start_date):
            return st
        if not v.start_date:
            return None
        if st is not None:  # same trip_id on a new service day: retire yesterday's state
            if self.keep_finished:
                self.finished.append(st)
            del self.trips[v.trip_id]
        sched = self.gtfs.schedule(v.trip_id)
        if sched is None or len(sched.stop_dist) < 2:
            return None
        origin = self._origin_for(v.start_date)
        dist = np.maximum.accumulate(sched.stop_dist.astype(float))
        times = np.maximum.accumulate(origin + sched.arr_sec.astype(float))
        st = TripState(v.trip_id, v.vehicle, sched.route_id, sched, self.gtfs.shape(sched.shape_id), origin, dist, times,
                       start_date=v.start_date)
        self.trips[v.trip_id] = st
        return st

    def observe(self, v: VehiclePos) -> TripState | None:
        st = self._state(v)
        if st is None or v.ts <= st.last_ts:
            return st
        if st.s is None:
            s, off = st.shape.project(v.lat, v.lon)
        else:
            s, off = st.shape.project(v.lat, v.lon, lo=st.s - 150, hi=st.s + 4000)
            if off > MAX_OFFROUTE_M:  # maybe the window was wrong; try globally
                s, off = st.shape.project(v.lat, v.lon)
        if off > MAX_OFFROUTE_M:
            return st
        if st.s is not None and s < st.s - 60:  # never move backwards along the trip
            s = st.s
        if st.traj:
            t0, s0 = st.traj[-1]
            if v.ts > t0:
                st.speed = 0.5 * st.speed + 0.5 * max(0.0, (s - s0) / (v.ts - t0))
        st.s = s
        st.last_ts = v.ts
        st.traj.append((v.ts, s))
        L = v.ts - float(st.sched_time_at(s))
        before_start = s < 50 and v.ts < st.stop_time[0]
        if st.kf is None:
            st.kf = LatenessKF(max(L, 0.0) if before_start else L, q=self.kf_q, tau=self.trend_tau)
            st.kf.t = v.ts
        else:
            st.kf.predict(v.ts)
            if not before_start:
                # position noise expressed in seconds at the scheduled pace
                pace = max(1.0, (st.stop_dist[-1] - st.stop_dist[0]) / max(60.0, st.stop_time[-1] - st.stop_time[0]))
                st.kf.update(L, (GPS_SIGMA_M / pace) ** 2 + 15.0**2)
        return st

    # ------------------------------------------------------------------ incidents
    def _incidents_ahead(self, st: TripState, now: float) -> list[tuple[float, dict]]:
        if self.incidents is None or st.s is None:
            return []
        out = []
        for inc in self.incidents(now):
            key = (inc["id"], st.sched.shape_id)
            d = self._inc_proj.get(key)
            if d is None:
                along, off = st.shape.project(inc["lat"], inc["lon"])
                d = along if off < 60 else -1.0
                self._inc_proj[key] = d
            if d > st.s:
                out.append((d, inc))
        return out

    # ------------------------------------------------------------------ prediction
    def features(self, st: TripState, now: float, idx: np.ndarray) -> np.ndarray:
        """Model features for each target stop (also used to train forecast.py)."""
        h = np.maximum(0.0, st.stop_time[idx] - float(st.sched_time_at(st.s)))
        L, Ld = st.kf.x
        lt = dt.datetime.fromtimestamp(now)
        inc = self._incidents_ahead(st, now)
        inc_flag = np.zeros(len(idx))
        for d, i in inc:
            inc_flag += (st.stop_dist[idx] > d) * INCIDENT_PENALTY_S.get(i["kind"], 60.0) / 60.0
        return np.stack([
            h / 600.0, np.full(len(idx), L / 300.0), np.full(len(idx), Ld), np.full(len(idx), st.speed / 10.0),
            np.full(len(idx), math.sin(2 * math.pi * lt.hour / 24)), np.full(len(idx), math.cos(2 * math.pi * lt.hour / 24)),
            np.full(len(idx), math.sqrt(st.kf.P[0, 0]) / 60.0), inc_flag,
            (st.stop_dist[idx] - st.s) / 5000.0,
        ], axis=1).astype(np.float32)

    def predict_state(self, st: TripState, now: float, use_incidents=True, use_trend=True, use_model=True):
        if st.kf is None or st.s is None:
            return None
        idx = np.nonzero(st.stop_dist > st.s + 30)[0]
        if len(idx) == 0:
            return None
        L, Ld = st.kf.x
        if not use_trend:
            Ld = 0.0
        h = np.maximum(0.0, st.stop_time[idx] - float(st.sched_time_at(st.s)))
        drift = Ld * self.trend_tau * (1 - np.exp(-h / self.trend_tau))
        eta = st.stop_time[idx] + L + drift
        incident = np.zeros(len(idx))
        if use_incidents:
            for d, inc in self._incidents_ahead(st, now):
                incident += (st.stop_dist[idx] > d) * INCIDENT_PENALTY_S.get(inc["kind"], 60.0)
        eta = eta + incident
        corr = np.zeros(len(idx))
        if use_model and self.residual is not None:
            corr = np.asarray(self.residual(self.features(st, now, idx)), dtype=float).reshape(-1)
            eta = eta + corr
        eta = np.maximum(eta, now)
        sigma = np.sqrt(st.kf.P[0, 0] + (h**2) * st.kf.P[1, 1] + (0.08 * h) ** 2 + 20.0**2)
        return {"stop_idx": idx, "stop_seq": st.sched.stop_seq[idx], "stop_id": st.sched.stop_ids[idx],
                "eta": eta, "sigma": sigma, "lateness": L, "trend": Ld, "incident_s": incident, "model_s": corr}

    def predict_trip(self, trip_id: str, now: float, **kw):
        st = self.trips.get(trip_id)
        return None if st is None else self.predict_state(st, now, **kw)


def actual_arrivals(st: TripState, max_gap_s: float = 150.0) -> dict[int, float]:
    """Ground-truth arrival time per stop index: when the map-matched trajectory
    first reaches the stop (linear interpolation between straddling fixes)."""
    out: dict[int, float] = {}
    tr = st.traj
    if len(tr) < 2:
        return out
    k = 0
    for (t0, s0), (t1, s1) in zip(tr, tr[1:]):
        while k < len(st.stop_dist) and st.stop_dist[k] - 30 <= s0:
            k += 1
        while k < len(st.stop_dist) and s0 < st.stop_dist[k] - 30 <= s1:
            if t1 - t0 <= max_gap_s and s1 > s0:
                f = (st.stop_dist[k] - 30 - s0) / (s1 - s0)
                out[k] = t0 + f * (t1 - t0)
            k += 1
    return out
