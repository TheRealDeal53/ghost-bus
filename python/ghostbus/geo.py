"""Computational geometry for map-matching: local planar projection and
vectorised point-to-polyline projection."""
from __future__ import annotations

import numpy as np

LAT0, LON0 = 47.6, -122.3
M_PER_DEG_LAT = 111_132.0
M_PER_DEG_LON = 111_320.0 * np.cos(np.radians(LAT0))


def to_xy(lat, lon) -> np.ndarray:
    """Equirectangular projection around Seattle (sub-metre error across King County)."""
    lat = np.asarray(lat, dtype=np.float64)
    lon = np.asarray(lon, dtype=np.float64)
    return np.stack([(lon - LON0) * M_PER_DEG_LON, (lat - LAT0) * M_PER_DEG_LAT], axis=-1)


def haversine_m(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000.0 * np.arcsin(np.sqrt(a))


class Polyline:
    """A route shape with cumulative distance; supports projecting points onto it."""

    def __init__(self, lat: np.ndarray, lon: np.ndarray):
        self.lat = np.asarray(lat, dtype=np.float64)
        self.lon = np.asarray(lon, dtype=np.float64)
        self.xy = to_xy(self.lat, self.lon)
        seg = np.diff(self.xy, axis=0)
        self.seg = seg
        self.seg_len2 = np.maximum((seg**2).sum(axis=1), 1e-9)
        self.cum = np.concatenate([[0.0], np.cumsum(np.sqrt((seg**2).sum(axis=1)))])
        self.length = float(self.cum[-1])

    def project(self, lat: float, lon: float, lo: float | None = None, hi: float | None = None):
        """Closest point on the polyline (optionally restricted to [lo, hi] metres along it).

        Returns (distance_along_m, perpendicular_offset_m)."""
        p = to_xy(lat, lon)
        a = self.xy[:-1]
        i0, i1 = 0, len(a)
        if lo is not None:
            i0 = max(0, int(np.searchsorted(self.cum, lo, side="right")) - 2)
        if hi is not None:
            i1 = min(len(a), int(np.searchsorted(self.cum, hi, side="left")) + 1)
        if i1 <= i0:
            i0, i1 = 0, len(a)
        a = a[i0:i1]
        d = self.seg[i0:i1]
        t = np.clip(((p - a) * d).sum(axis=1) / self.seg_len2[i0:i1], 0.0, 1.0)
        proj = a + d * t[:, None]
        dist2 = ((proj - p) ** 2).sum(axis=1)
        k = int(np.argmin(dist2))
        along = self.cum[i0 + k] + t[k] * np.sqrt(self.seg_len2[i0 + k])
        return float(along), float(np.sqrt(dist2[k]))

    def project_many(self, lat, lon) -> tuple[np.ndarray, np.ndarray]:
        """Unconstrained projection of many points (used for stops and cameras)."""
        pts = to_xy(lat, lon).reshape(-1, 2)
        out_d = np.empty(len(pts))
        out_o = np.empty(len(pts))
        a, d = self.xy[:-1], self.seg
        for j in range(0, len(pts), 256):
            p = pts[j : j + 256, None, :]
            t = np.clip(((p - a) * d).sum(-1) / self.seg_len2, 0.0, 1.0)
            proj = a + d * t[..., None]
            dist2 = ((proj - p) ** 2).sum(-1)
            k = dist2.argmin(axis=1)
            rows = np.arange(len(k))
            out_d[j : j + 256] = self.cum[k] + t[rows, k] * np.sqrt(self.seg_len2[k])
            out_o[j : j + 256] = np.sqrt(dist2[rows, k])
        return out_d, out_o

    def point_at(self, along: float) -> tuple[float, float]:
        along = float(np.clip(along, 0, self.length))
        i = int(np.clip(np.searchsorted(self.cum, along) - 1, 0, len(self.seg) - 1))
        t = (along - self.cum[i]) / max(np.sqrt(self.seg_len2[i]), 1e-9)
        lat = self.lat[i] + t * (self.lat[i + 1] - self.lat[i])
        lon = self.lon[i] + t * (self.lon[i + 1] - self.lon[i])
        return float(lat), float(lon)
