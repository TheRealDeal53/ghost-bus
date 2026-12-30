"""Compact, numpy-only schedule: every trip's stop times, distances and route shape.

GTFS repeats itself: thousands of trips share a stop pattern, and many share a timing
profile too. Storing each once turns 100+ MB of CSV into a few MB that a serverless
function can load. Training and the live site read this same file, so features cannot
differ between them.

  python -m ghostbus.schedpack [out.npz]
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np

M_PER_DEG = 111_132.0  # same planar projection as geo.py, which measured the stop distances
LAT0 = 47.6
KX = float(111_320.0 * np.cos(np.radians(LAT0)))


def to_xy(lat, lon):
    return np.asarray(lon, float) * KX, np.asarray(lat, float) * M_PER_DEG


def build(out: Path) -> dict:
    from .gtfs_static import GTFS
    g = GTFS()
    shapes, patterns, profiles = {}, {}, {}
    stop_ids = list(g.stops.index)
    stop_ix = {s: i for i, s in enumerate(stop_ids)}
    trips = {}
    services = sorted(g.trips.service_id.unique())
    svc_ix = {s: i for i, s in enumerate(services)}
    for tid, (a, b) in g.trip_rows.items():
        if tid not in g.trips.index or b - a < 2:
            continue
        t = g.trips.loc[tid]
        sid = t.shape_id
        if sid not in shapes:
            shapes[sid] = (len(shapes), g.shape_pts[sid])
        pkey = (sid, g.st_stop[a:b].tobytes() if g.st_stop.dtype != object else tuple(g.st_stop[a:b]), g.st_seq[a:b].tobytes())
        if pkey not in patterns:
            patterns[pkey] = (len(patterns), shapes[sid][0], g.st_seq[a:b].copy(),
                              np.array([stop_ix[s] for s in g.st_stop[a:b]]), np.maximum.accumulate(g.schedule(tid).stop_dist))
        pi = patterns[pkey][0]
        off = g.st_arr[a:b] - g.st_arr[a]
        rkey = (pi, off.tobytes())
        if rkey not in profiles:
            profiles[rkey] = (len(profiles), pi, off.copy())
        trips[tid] = (str(t.route_id), str(t.trip_headsign), svc_ix[t.service_id], profiles[rkey][0], int(g.st_arr[a]),
                      int(t.direction_id), str(t.block_id))
    pats = [p for p in patterns.values()]
    prof = [p for p in profiles.values()]
    shp = [s[1] for s in shapes.values()]
    ends = lambda xs: np.cumsum([0] + [len(x) for x in xs]).astype(np.int32)
    tids = list(trips)
    routes = sorted({v[0] for v in trips.values()})
    heads = sorted({v[1] for v in trips.values()})
    blocks = sorted({v[6] for v in trips.values()})
    rix, hix, bix = ({x: i for i, x in enumerate(v)} for v in (routes, heads, blocks))
    s = g.stops
    meta = {"routes": routes, "route_names": [str(g.route_name.get(r, r)) for r in routes], "heads": heads,
            "services": services, "stops": stop_ids, "stop_names": [str(x) for x in s.stop_name],
            "calendar": g.calendar.to_dict("records"),
            "calendar_dates": g.calendar_dates[["service_id", "date", "exception_type"]].values.tolist()}
    np.savez_compressed(
        out, meta=np.frombuffer(json.dumps(meta).encode(), np.uint8),
        trip_ids=np.array(tids), trip_route=np.array([rix[trips[t][0]] for t in tids], np.int16),
        trip_head=np.array([hix[trips[t][1]] for t in tids], np.int16), trip_svc=np.array([trips[t][2] for t in tids], np.int16),
        trip_prof=np.array([trips[t][3] for t in tids], np.int32), trip_start=np.array([trips[t][4] for t in tids], np.int32),
        trip_dir=np.array([trips[t][5] for t in tids], np.int8), trip_block=np.array([bix[trips[t][6]] for t in tids], np.int32),
        prof_pat=np.array([p[1] for p in prof], np.int32), prof_end=ends([p[2] for p in prof]),
        prof_off=np.concatenate([p[2] for p in prof]).astype(np.int32),
        pat_shape=np.array([p[1] for p in pats], np.int32), pat_end=ends([p[2] for p in pats]),
        pat_seq=np.concatenate([p[2] for p in pats]).astype(np.int16), pat_stop=np.concatenate([p[3] for p in pats]).astype(np.int16),
        pat_dist=np.concatenate([p[4] for p in pats]).astype(np.float32),
        shape_end=ends([x[0] for x in shp]), shape_lat=np.concatenate([x[0] for x in shp]), shape_lon=np.concatenate([x[1] for x in shp]),
        stop_lat=s.stop_lat.to_numpy(float), stop_lon=s.stop_lon.to_numpy(float))
    return {"trips": len(tids), "patterns": len(pats), "profiles": len(prof), "shapes": len(shp),
            "kb": out.stat().st_size // 1024}


class Trip:
    __slots__ = ("trip_id", "route", "route_name", "head", "dir", "seq", "stop", "dist", "off", "start", "shape", "svc")


class Pack:
    def __init__(self, path):
        z = np.load(path)
        for k in z.files:
            if k not in ("meta", "trip_ids"):
                setattr(self, k, z[k])
        self.meta = json.loads(z["meta"].tobytes().decode())
        self.ix = {t: i for i, t in enumerate(z["trip_ids"].tolist())}
        self.stop_index = {s: i for i, s in enumerate(self.meta["stops"])}
        self.sx, self.sy = to_xy(self.shape_lat, self.shape_lon)
        self._shape, self._trip, self._svc = {}, {}, {}

    def trip(self, tid: str) -> Trip | None:
        t = self._trip.get(tid)
        if t is None:
            i = self.ix.get(tid)
            if i is None:
                return None
            t = Trip()
            pr = int(self.trip_prof[i]); pa = int(self.prof_pat[pr])
            a, b = self.pat_end[pa], self.pat_end[pa + 1]
            t.trip_id, t.route = tid, self.meta["routes"][self.trip_route[i]]
            t.route_name, t.head = self.meta["route_names"][self.trip_route[i]], self.meta["heads"][self.trip_head[i]]
            t.dir, t.start, t.svc = int(self.trip_dir[i]), int(self.trip_start[i]), int(self.trip_svc[i])
            t.seq, t.stop, t.dist = self.pat_seq[a:b].astype(int), self.pat_stop[a:b], self.pat_dist[a:b].astype(float)
            t.off = self.prof_off[self.prof_end[pr]:self.prof_end[pr + 1]].astype(float)
            t.shape = int(self.pat_shape[pa])
            self._trip[tid] = t
        return t

    def directions(self) -> dict[str, list[tuple[str, list[int]]]]:
        """Route name -> [(where it goes, stop indices in travel order)], one entry per direction.

        A direction's patterns differ (short turns, branches): start from the most used one and
        slot the stops that only other patterns serve in after the stop they follow."""
        out: dict[str, list] = {}
        for r, name in enumerate(self.meta["route_names"]):
            for d in (0, 1):
                m = (self.trip_route == r) & (self.trip_dir == d)
                if not m.any():
                    continue
                pats, n = np.unique(self.prof_pat[self.trip_prof[m]], return_counts=True)
                stops: list[int] = []
                for p in pats[np.argsort(-n, kind="stable")]:
                    at = 0
                    for s in self.pat_stop[self.pat_end[p]:self.pat_end[p + 1]].tolist():
                        if s in stops:
                            at = stops.index(s) + 1
                        else:
                            stops.insert(at, s)
                            at += 1
                heads: dict[str, int] = {}
                for h, k in zip(*np.unique(self.trip_head[m], return_counts=True)):
                    label = self.meta["heads"][h].split(" Via ")[0]
                    heads[label] = heads.get(label, 0) + int(k)
                out.setdefault(name, []).append((" / ".join(sorted(heads, key=lambda x: -heads[x])[:2]), stops))
        return out

    def busy(self) -> list[int]:
        """How many of the schedule's trips stop at each stop: of two stops with one name, people mostly mean the busier one."""
        n = np.bincount(self.prof_pat[self.trip_prof], minlength=len(self.pat_end) - 1)
        out = np.zeros(len(self.meta["stops"]), np.int64)
        np.add.at(out, self.pat_stop, np.repeat(n, np.diff(self.pat_end)))
        return out.tolist()

    def last_day(self) -> str:
        """The last day this timetable is meant for: Metro changes its routes twice a year. (A few odd services are listed far beyond it.)"""
        n = dict(zip(self.meta["services"], np.bincount(self.trip_svc, minlength=len(self.meta["services"])).tolist()))
        ends = sorted((c["end_date"], n.get(c["service_id"], 0)) for c in self.meta["calendar"])
        half, seen = sum(k for _, k in ends) / 2, 0
        for day, k in ends:
            seen += k
            if seen >= half:
                return day
        return "99991231"

    def services(self, yyyymmdd: str) -> np.ndarray:
        """Which services run on this date (bool per service)."""
        on = self._svc.get(yyyymmdd)
        if on is None:
            day = dt.datetime.strptime(yyyymmdd, "%Y%m%d").strftime("%A").lower()
            run = {c["service_id"] for c in self.meta["calendar"] if c[day] == "1" and c["start_date"] <= yyyymmdd <= c["end_date"]}
            for sid, date, kind in self.meta["calendar_dates"]:
                if date == yyyymmdd:
                    (run.add if kind == "1" else run.discard)(sid)
            on = self._svc[yyyymmdd] = np.array([s in run for s in self.meta["services"]])
        return on

    def shape(self, i: int):
        s = self._shape.get(i)
        if s is None:
            a, b = self.shape_end[i], self.shape_end[i + 1]
            x, y = self.sx[a:b], self.sy[a:b]
            dx, dy = np.diff(x), np.diff(y)
            ln = np.hypot(dx, dy)
            s = self._shape[i] = (x, y, dx, dy, np.maximum(ln * ln, 1e-9), ln, np.concatenate([[0.0], np.cumsum(ln)]))
        return s

    def project(self, i: int, lat: float, lon: float, lo: float, hi: float) -> tuple[float, float]:
        """(metres along the shape, metres off it), searching only the lo..hi stretch."""
        x, y, dx, dy, l2, ln, cum = self.shape(i)
        a = max(0, int(np.searchsorted(cum, lo, "right")) - 1)
        b = min(len(dx), max(a + 1, int(np.searchsorted(cum, hi, "left"))))
        px, py = lon * KX, lat * M_PER_DEG
        u = np.clip(((px - x[a:b]) * dx[a:b] + (py - y[a:b]) * dy[a:b]) / l2[a:b], 0, 1)
        d = np.hypot(x[a:b] + u * dx[a:b] - px, y[a:b] + u * dy[a:b] - py)
        k = int(np.argmin(d))
        return float(cum[a + k] + u[k] * ln[a + k]), float(d[k])


if __name__ == "__main__":
    from . import DATA
    print(build(Path(sys.argv[1]) if len(sys.argv) > 1 else DATA / "models" / "schedpack.npz"))
