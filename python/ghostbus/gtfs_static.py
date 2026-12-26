"""Static GTFS (King County Metro schedule): routes, trips, stop times, shapes,
service calendars. Parsed once with pandas and cached as numpy arrays."""
from __future__ import annotations

import datetime as dt
import os
import pickle
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import DATA, TZ
from .geo import Polyline

GTFS_URL = "https://metro.kingcounty.gov/GTFS/google_transit.zip"
CACHE_VERSION = 2


def _hms_to_sec(s: pd.Series) -> np.ndarray:
    parts = s.str.split(":", expand=True).astype(np.int32)
    return (parts[0] * 3600 + parts[1] * 60 + parts[2]).to_numpy(np.int32)


@dataclass
class TripSchedule:
    trip_id: str
    route_id: str
    direction_id: int
    shape_id: str
    headsign: str
    block_id: str
    stop_seq: np.ndarray   # int32
    stop_ids: np.ndarray   # object
    arr_sec: np.ndarray    # seconds after service-day noon-12h
    stop_dist: np.ndarray  # metres along shape (projected)


class GTFS:
    def __init__(self, root: Path | str = DATA / "static" / "gtfs"):
        self.root = Path(root)
        cache = self.root.parent / "gtfs_cache.pkl"
        if cache.exists() and cache.stat().st_mtime >= (self.root / "trips.txt").stat().st_mtime:
            with open(cache, "rb") as f:
                d = pickle.load(f)
            if d.get("version") == CACHE_VERSION:
                self.__dict__.update(d["data"])
                self._shape_cache = {}
                return
        self._load()
        tmp = cache.with_name(f"{cache.name}.{os.getpid()}")
        with open(tmp, "wb") as f:
            data = {k: v for k, v in self.__dict__.items() if not k.startswith("_shape_cache") and k != "root"}
            pickle.dump({"version": CACHE_VERSION, "data": data}, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, cache)  # another process may be reading the old one

    @staticmethod
    def download(dest: Path = DATA / "static", only_if_missing: bool = False) -> None:
        """Safe to call from several processes sharing `dest`: one downloads at a time, and files appear
        whole. trips.txt comes last, so its presence means the schedule is complete."""
        import fcntl
        import tempfile

        import requests

        (dest / "gtfs").mkdir(parents=True, exist_ok=True)
        with open(dest / ".download.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if only_if_missing and (dest / "gtfs" / "trips.txt").exists():
                return
            r = requests.get(GTFS_URL, timeout=60)
            r.raise_for_status()
            with tempfile.TemporaryDirectory(dir=dest) as tmp:
                z = Path(tmp) / "google_transit.zip"
                z.write_bytes(r.content)
                zipfile.ZipFile(z).extractall(Path(tmp) / "gtfs")
                for f in sorted((Path(tmp) / "gtfs").iterdir(), key=lambda f: f.name == "trips.txt"):
                    os.replace(f, dest / "gtfs" / f.name)
                os.replace(z, dest / z.name)

    def _load(self) -> None:
        r = self.root
        routes = pd.read_csv(r / "routes.txt", dtype=str)
        self.route_name = dict(zip(routes.route_id, routes.route_short_name.fillna(routes.route_long_name)))
        trips = pd.read_csv(r / "trips.txt", dtype=str)
        self.trips = trips.set_index("trip_id")[["route_id", "service_id", "direction_id", "shape_id", "trip_headsign", "block_id"]]
        st = pd.read_csv(r / "stop_times.txt", dtype={"trip_id": str, "stop_id": str},
                         usecols=["trip_id", "arrival_time", "stop_id", "stop_sequence"])
        st = st.sort_values(["trip_id", "stop_sequence"], kind="stable")
        self.st_trip = st.trip_id.to_numpy()
        self.st_seq = st.stop_sequence.to_numpy(np.int32)
        self.st_stop = st.stop_id.to_numpy()
        self.st_arr = _hms_to_sec(st.arrival_time)
        tid, start = np.unique(self.st_trip, return_index=True)
        ends = np.append(start[1:], len(self.st_trip))
        self.trip_rows = {t: (int(a), int(b)) for t, a, b in zip(tid, start, ends)}
        stops = pd.read_csv(r / "stops.txt", dtype={"stop_id": str})
        self.stops = stops.set_index("stop_id")[["stop_name", "stop_lat", "stop_lon"]]
        shapes = pd.read_csv(r / "shapes.txt", dtype={"shape_id": str}).sort_values(["shape_id", "shape_pt_sequence"])
        self.shape_pts = {
            sid: (g.shape_pt_lat.to_numpy(), g.shape_pt_lon.to_numpy()) for sid, g in shapes.groupby("shape_id", sort=False)
        }
        cal = pd.read_csv(r / "calendar.txt", dtype=str)
        self.calendar = cal
        self.calendar_dates = pd.read_csv(r / "calendar_dates.txt", dtype=str)
        self.trip_start = {t: int(self.st_arr[a]) for t, (a, b) in self.trip_rows.items()}
        self.trip_end = {t: int(self.st_arr[b - 1]) for t, (a, b) in self.trip_rows.items()}
        self._shape_cache = {}

    # ------------------------------------------------------------ geometry
    def shape(self, shape_id: str) -> Polyline:
        p = self._shape_cache.get(shape_id)
        if p is None:
            lat, lon = self.shape_pts[shape_id]
            p = self._shape_cache[shape_id] = Polyline(lat, lon)
        return p

    @lru_cache(maxsize=20000)
    def schedule(self, trip_id: str) -> TripSchedule | None:
        if trip_id not in self.trip_rows or trip_id not in self.trips.index:
            return None
        a, b = self.trip_rows[trip_id]
        t = self.trips.loc[trip_id]
        stop_ids = self.st_stop[a:b]
        shape = self.shape(t.shape_id)
        s = self.stops.loc[stop_ids]
        # Project stops onto the shape in order so loops don't snap to the wrong leg.
        dist = np.empty(len(stop_ids))
        lo = 0.0
        for i, (la, lo_) in enumerate(zip(s.stop_lat.to_numpy(), s.stop_lon.to_numpy())):
            d, _ = shape.project(la, lo_, lo=max(0.0, lo - 50), hi=lo + 20000)
            dist[i] = d
            lo = d
        return TripSchedule(trip_id, t.route_id, int(t.direction_id), t.shape_id, str(t.trip_headsign),
                            str(t.block_id), self.st_seq[a:b], stop_ids, self.st_arr[a:b], dist)

    # ------------------------------------------------------------ calendar
    def active_services(self, day: dt.date) -> set[str]:
        ds = day.strftime("%Y%m%d")
        wd = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][day.weekday()]
        c = self.calendar
        on = set(c[(c[wd] == "1") & (c.start_date <= ds) & (c.end_date >= ds)].service_id)
        cd = self.calendar_dates[self.calendar_dates.date == ds]
        on |= set(cd[cd.exception_type == "1"].service_id)
        on -= set(cd[cd.exception_type == "2"].service_id)
        return on

    @staticmethod
    def service_day_origin(day: dt.date) -> float:
        """Epoch seconds of 'noon minus 12h' local time on the service day (GTFS time zero)."""
        noon = dt.datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo(TZ))
        return noon.timestamp() - 12 * 3600

    def scheduled_trips(self, day: dt.date) -> pd.DataFrame:
        services = self.active_services(day)
        t = self.trips[self.trips.service_id.isin(services)].copy()
        t = t[t.index.isin(self.trip_rows.keys())]
        origin = self.service_day_origin(day)
        t["start_ts"] = [origin + self.trip_start[i] for i in t.index]
        t["end_ts"] = [origin + self.trip_end[i] for i in t.index]
        return t
