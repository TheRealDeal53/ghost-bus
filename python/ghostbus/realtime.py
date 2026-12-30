"""GTFS-realtime decoding (VehiclePositions + TripUpdates) and archive replay."""
from __future__ import annotations

import gzip
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import requests
from google.transit import gtfs_realtime_pb2 as rt

from . import DATA

VP_URL = "https://s3.amazonaws.com/kcm-alerts-realtime-prod/vehiclepositions.pb"
TU_URL = "https://s3.amazonaws.com/kcm-alerts-realtime-prod/tripupdates.pb"
CANCELED = rt.TripDescriptor.CANCELED
SKIPPED = rt.TripUpdate.StopTimeUpdate.SKIPPED


@dataclass
class VehiclePos:
    vehicle: str
    trip_id: str
    route_id: str
    start_date: str
    direction: int
    lat: float
    lon: float
    ts: int  # vehicle report time, epoch seconds
    stop_seq: int | None
    stop_id: str
    status: int
    speed: float | None
    bearing: float | None


@dataclass
class StopPred:
    seq: int
    stop_id: str
    arr: int | None   # predicted epoch seconds
    delay: int | None
    skipped: bool


@dataclass
class TripPred:
    trip_id: str
    route_id: str
    start_date: str
    vehicle: str
    canceled: bool
    ts: int | None
    stops: list[StopPred] = field(default_factory=list)


def parse_vehicle_positions(data: bytes) -> tuple[int, list[VehiclePos]]:
    f = rt.FeedMessage()
    f.ParseFromString(data)
    out = []
    for e in f.entity:
        if not e.HasField("vehicle"):
            continue
        v = e.vehicle
        p = v.position
        out.append(VehiclePos(
            vehicle=v.vehicle.id or e.id, trip_id=v.trip.trip_id, route_id=v.trip.route_id,
            start_date=v.trip.start_date, direction=v.trip.direction_id, lat=p.latitude, lon=p.longitude,
            ts=int(v.timestamp or f.header.timestamp),
            stop_seq=v.current_stop_sequence if v.HasField("current_stop_sequence") else None,
            stop_id=v.stop_id, status=int(v.current_status),
            speed=p.speed if p.HasField("speed") else None, bearing=p.bearing if p.HasField("bearing") else None))
    return int(f.header.timestamp), out


def parse_trip_updates(data: bytes) -> tuple[int, list[TripPred]]:
    f = rt.FeedMessage()
    f.ParseFromString(data)
    out = []
    for e in f.entity:
        if not e.HasField("trip_update"):
            continue
        t = e.trip_update
        tp = TripPred(trip_id=t.trip.trip_id, route_id=t.trip.route_id, start_date=t.trip.start_date,
                      vehicle=t.vehicle.id, canceled=t.trip.schedule_relationship == CANCELED,
                      ts=int(t.timestamp) if t.HasField("timestamp") else None)
        for s in t.stop_time_update:
            ev = s.arrival if s.HasField("arrival") else (s.departure if s.HasField("departure") else None)
            tp.stops.append(StopPred(seq=s.stop_sequence, stop_id=s.stop_id,
                                     arr=int(ev.time) if ev is not None and ev.HasField("time") else None,
                                     delay=int(ev.delay) if ev is not None and ev.HasField("delay") else None,
                                     skipped=s.schedule_relationship == SKIPPED))
        out.append(tp)
    return int(f.header.timestamp), out


def fetch_live() -> tuple[bytes, bytes]:
    h = {"User-Agent": "transit-reliability/1.0"}
    return requests.get(VP_URL, headers=h, timeout=20).content, requests.get(TU_URL, headers=h, timeout=20).content


_SNAP = re.compile(r"(vp|tu)_(\d+)\.pb\.gz$")


def archive_snapshots(root: Path = DATA / "raw", start: int | None = None, end: int | None = None) -> list[int]:
    """Snapshot times (epoch s) for which both feeds were archived."""
    seen: dict[int, set] = {}
    for p in root.glob("*/*.pb.gz"):
        m = _SNAP.search(p.name)
        if m:
            seen.setdefault(int(m.group(2)), set()).add(m.group(1))
    ts = sorted(t for t, k in seen.items() if k == {"vp", "tu"})
    return [t for t in ts if (start is None or t >= start) and (end is None or t <= end)]


def load_snapshot(t: int, root: Path = DATA / "raw") -> tuple[bytes, bytes]:
    import time

    day = time.strftime("%Y%m%d", time.localtime(t))
    d = root / day
    return gzip.open(d / f"vp_{t}.pb.gz").read(), gzip.open(d / f"tu_{t}.pb.gz").read()


def iter_archive(root: Path = DATA / "raw", start=None, end=None) -> Iterator[tuple[int, bytes, bytes]]:
    for t in archive_snapshots(root, start, end):
        try:
            vp, tu = load_snapshot(t, root)
        except (OSError, EOFError):
            continue
        yield t, vp, tu
