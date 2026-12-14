"""Analytics lake: raw GTFS-rt snapshots -> partitioned Parquet.

The archive (data/raw) is the source of truth; this rebuilds the lake from it, so
every downstream number (SQL, dbt, Spark, models) reproduces from the archive.

  data/lake/positions/date=YYYY-MM-DD/part-*.parquet      one row per vehicle per snapshot
  data/lake/trip_updates/date=YYYY-MM-DD/part-*.parquet   one row per trip per snapshot
  data/lake/snapshots/date=YYYY-MM-DD/part-*.parquet      one row per poll: feed health
  data/lake/static/{routes,trips,stop_times,stops,shapes,calendar,calendar_dates}.parquet

Times are kept three ways so skew can be measured, not assumed away:
  receipt_ts  when our poller received the snapshot (archive file name)
  header_ts   the feed's own header timestamp
  vehicle_ts  the vehicle's report time (event time)

  python -m ghostbus.lake export [--since YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import datetime as dt
import shutil
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from zoneinfo import ZoneInfo

from . import DATA
from . import TZ as _TZ
from .realtime import archive_snapshots, load_snapshot, parse_trip_updates, parse_vehicle_positions

LAKE = DATA / "lake"
TZ = ZoneInfo(_TZ)

POS_SCHEMA = pa.schema([
    ("receipt_ts", pa.int64()), ("header_ts", pa.int64()), ("vehicle_ts", pa.int64()),
    ("vehicle", pa.string()), ("trip_id", pa.string()), ("route_id", pa.string()),
    ("start_date", pa.string()), ("direction", pa.int8()),
    ("lat", pa.float64()), ("lon", pa.float64()), ("bearing", pa.float32()), ("speed", pa.float32()),
    ("stop_seq", pa.int32()), ("stop_id", pa.string()), ("status", pa.int8()),
])
TU_SCHEMA = pa.schema([
    ("receipt_ts", pa.int64()), ("header_ts", pa.int64()), ("update_ts", pa.int64()),
    ("trip_id", pa.string()), ("route_id", pa.string()), ("start_date", pa.string()), ("vehicle", pa.string()),
    ("canceled", pa.bool_()), ("n_stops", pa.int32()), ("n_skipped", pa.int32()),
    ("next_stop_seq", pa.int32()), ("next_stop_id", pa.string()), ("next_arrival_ts", pa.int64()),
    ("next_delay_s", pa.int32()), ("last_stop_seq", pa.int32()), ("last_arrival_ts", pa.int64()),
])
SNAP_SCHEMA = pa.schema([
    ("receipt_ts", pa.int64()), ("vp_header_ts", pa.int64()), ("tu_header_ts", pa.int64()),
    ("n_vehicles", pa.int32()), ("n_trip_updates", pa.int32()), ("vp_bytes", pa.int32()), ("tu_bytes", pa.int32()),
])


def _local_date(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")


class _PartWriter:
    """Buffers rows per date partition and flushes them as Parquet parts."""

    def __init__(self, root: Path, schema: pa.Schema, rows_per_part: int = 500_000):
        self.root, self.schema, self.limit = root, schema, rows_per_part
        self.buf: dict[str, dict[str, list]] = {}
        self.counts: dict[str, int] = {}
        self.parts: dict[str, int] = {}
        self.total = 0

    def add(self, date: str, row: tuple) -> None:
        cols = self.buf.setdefault(date, {f.name: [] for f in self.schema})
        for f, v in zip(self.schema, row):
            cols[f.name].append(v)
        self.counts[date] = self.counts.get(date, 0) + 1
        if self.counts[date] >= self.limit:
            self._flush(date)

    def _flush(self, date: str) -> None:
        cols = self.buf.pop(date, None)
        n = self.counts.pop(date, 0)
        if not n:
            return
        d = self.root / f"date={date}"
        d.mkdir(parents=True, exist_ok=True)
        k = self.parts.get(date, 0)
        self.parts[date] = k + 1
        pq.write_table(pa.table(cols, schema=self.schema), d / f"part-{k:04d}.parquet",
                       compression="zstd", row_group_size=128_000)
        self.total += n

    def close(self) -> None:
        for date in list(self.buf):
            self._flush(date)


def export(since: str | None = None, root: Path = DATA / "raw", out: Path = LAKE) -> dict:
    start = None
    if since:
        start = int(dt.datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=TZ).timestamp())
    for t in ("positions", "trip_updates", "snapshots"):
        shutil.rmtree(out / t, ignore_errors=True)
    pos = _PartWriter(out / "positions", POS_SCHEMA)
    tus = _PartWriter(out / "trip_updates", TU_SCHEMA)
    snaps = _PartWriter(out / "snapshots", SNAP_SCHEMA, rows_per_part=10**9)
    t0 = time.time()
    stamps = archive_snapshots(root, start)
    skipped = 0
    for i, t in enumerate(stamps):
        try:
            vp, tu = load_snapshot(t, root)
            vh, vps = parse_vehicle_positions(vp)
            th, tps = parse_trip_updates(tu)
        except Exception:  # truncated or corrupt snapshot: skip it, the gap shows up in snapshots
            skipped += 1
            continue
        date = _local_date(t)
        snaps.add(date, (t, vh, th, len(vps), len(tps), len(vp), len(tu)))
        for v in vps:
            pos.add(date, (t, vh, v.ts, v.vehicle, v.trip_id or None, v.route_id or None, v.start_date or None,
                           v.direction, v.lat, v.lon, v.bearing, v.speed, v.stop_seq, v.stop_id or None, v.status))
        for p in tps:
            live = [s for s in p.stops if not s.skipped and s.arr]
            nxt = min(live, key=lambda s: s.seq) if live else None
            last = max(live, key=lambda s: s.seq) if live else None
            tus.add(date, (t, th, p.ts, p.trip_id, p.route_id or None, p.start_date or None, p.vehicle or None,
                           p.canceled, len(p.stops), sum(s.skipped for s in p.stops),
                           nxt.seq if nxt else None, nxt.stop_id if nxt else None, nxt.arr if nxt else None,
                           nxt.delay if nxt else None, last.seq if last else None, last.arr if last else None))
        if i % 500 == 0:
            print(f"  {i}/{len(stamps)} snapshots", flush=True)
    for w in (pos, tus, snaps):
        w.close()
    export_static(out / "static")
    return {"snapshots": snaps.total, "skipped_corrupt": skipped, "positions": pos.total, "trip_updates": tus.total,
            "seconds": round(time.time() - t0, 1)}


def export_static(out: Path, gtfs_dir: Path = DATA / "static" / "gtfs") -> None:
    import pandas as pd
    out.mkdir(parents=True, exist_ok=True)
    str_cols = {"route_id": str, "trip_id": str, "service_id": str, "shape_id": str, "stop_id": str,
                "route_short_name": str, "date": str, "start_date": str, "end_date": str}
    for name in ("routes", "trips", "stop_times", "stops", "shapes", "calendar", "calendar_dates"):
        f = gtfs_dir / f"{name}.txt"
        if f.exists():
            pd.read_csv(f, dtype=str_cols, low_memory=False).to_parquet(out / f"{name}.parquet", index=False)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--since")
    a = ap.parse_args(argv)
    if a.cmd == "export":
        print(export(a.since))


if __name__ == "__main__":
    main()
