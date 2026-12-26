"""Ingest service.

  produce   poll the live GTFS-rt feeds every 30 s (or --replay the raw archive)
            and publish raw protobuf snapshots to Kafka
  consume   Kafka consumer group: pair each snapshot's TripUpdates and
            VehiclePositions, enrich, append to GhostDB, track ghost trips
  direct    same pipeline without a broker (live or --replay)

Topics carry the raw protobuf bytes keyed by snapshot time, so consumers are
replayable and the producer stays dumb. Offsets are committed only after the
rows are in GhostDB (at-least-once); the consumer de-duplicates by
(vehicle, report time) against what the table already holds, so redelivery after
a crash does not create duplicate rows. A message that cannot be decoded goes to
data/deadletter and is skipped; a snapshot whose other half never arrives is
dropped once newer ones have been processed. Neither can block progress.
chaos/ingest_crash.py tests all of this with kill -9.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from functools import lru_cache

from . import DATA

TOPIC_VP = "kcm.vehicle_positions"
TOPIC_TU = "kcm.trip_updates"
log = logging.getLogger("ghostbus.ingest")


def _stop_flag():
    stop = {"v": False}

    def h(*_):
        stop["v"] = True

    signal.signal(signal.SIGINT, h)
    signal.signal(signal.SIGTERM, h)
    return stop


def snapshots(replay: bool, interval: float, speed: float, start=None, end=None):
    from .realtime import fetch_live, iter_archive

    if replay:
        prev = None
        for t, vp, tu in iter_archive(start=start, end=end):
            if speed > 0 and prev is not None:
                time.sleep(max(0.0, (t - prev) / speed))
            prev = t
            yield t, vp, tu
        return
    while True:
        t0 = time.time()
        try:
            vp, tu = fetch_live()
            yield int(t0), vp, tu
        except Exception as e:
            log.warning("fetch failed: %s", e)
        time.sleep(max(0.0, interval - (time.time() - t0)))


def produce(a) -> None:
    from kafka import KafkaProducer

    p = KafkaProducer(bootstrap_servers=a.bootstrap, compression_type="gzip", acks="all",
                      max_request_size=8 * 1024 * 1024, linger_ms=50)
    stop = _stop_flag()
    n = 0
    for t, vp, tu in snapshots(a.replay, a.interval, a.speed):
        key = str(t).encode()
        p.send(TOPIC_TU, key=key, value=tu, timestamp_ms=t * 1000)
        p.send(TOPIC_VP, key=key, value=vp, timestamp_ms=t * 1000)
        n += 1
        if n % 20 == 0:
            p.flush()
            log.info("published %d snapshots (latest %s)", n, t)
        if stop["v"]:
            break
    p.flush()
    p.close()
    log.info("producer done: %d snapshots", n)


def _open_pipeline(a):
    from .db import GhostDB
    from .gtfs_static import GTFS
    from .pipeline import Pipeline
    from .store import Store

    db = GhostDB(a.db)
    return db, Pipeline(db, GTFS(), Store(a.store))


class Metrics:
    """Prometheus metrics of the pipeline."""

    def __init__(self):
        from prometheus_client import Counter, Gauge, Histogram
        self.snapshots = Counter("ghostbus_ingest_snapshots_total", "snapshots stored")
        self.rows = Counter("ghostbus_ingest_rows_total", "new positions stored")
        self.dupes = Counter("ghostbus_ingest_duplicates_total", "repeated vehicle reports discarded")
        self.poison = Counter("ghostbus_ingest_dead_letters_total", "undecodable snapshots set aside")
        self.orphans = Counter("ghostbus_ingest_orphans_total", "snapshots whose other half never came")
        self.seconds = Histogram("ghostbus_ingest_snapshot_seconds", "time to process one snapshot",
                                 buckets=(.01, .025, .05, .1, .25, .5, 1, 2.5, 5))
        self.feed_time = Gauge("ghostbus_ingest_feed_timestamp_seconds", "agency timestamp of the newest stored snapshot")
        self.db_bytes_per_row = Gauge("ghostbus_db_encoded_bytes_per_row", "compressed bytes per sealed row")
        self.db_rows = Gauge("ghostbus_db_rows", "rows in GhostDB")


def store_snapshot(pipe, m: Metrics, key: bytes, v: dict[str, bytes], deadletter=DATA / "deadletter") -> int:
    """Store one snapshot; data nobody can decode is set aside instead of crashing the consumer forever."""
    from google.protobuf.message import DecodeError
    t, d0 = time.perf_counter(), pipe.dupes
    try:
        n = pipe.on_snapshot(v["vp"], v["tu"])
    except DecodeError as e:
        deadletter.mkdir(parents=True, exist_ok=True)
        for kind, data in v.items():
            (deadletter / f"{kind}_{key.decode(errors='replace')}.pb").write_bytes(data)
        m.poison.inc()
        log.error("snapshot %s cannot be decoded (%s); set aside in %s", key, e, deadletter)
        return 0
    m.seconds.observe(time.perf_counter() - t)
    m.snapshots.inc()
    m.rows.inc(n)
    m.dupes.inc(pipe.dupes - d0)
    m.feed_time.set(pipe.last_header_ts)
    if int(m.snapshots._value.get()) % 20 == 1:
        st = pipe.db.stats()
        m.db_rows.set(st["rows"])
        m.db_bytes_per_row.set(sum(st["column_bytes"].values()) / max(1, st["sealed_rows"]))
    return n


@lru_cache(maxsize=1)
def metrics() -> Metrics:
    """One set per process: a Prometheus metric can be registered only once."""
    return Metrics()


ORPHAN_AFTER_S = 120  # a half whose partner is this much older than the newest complete snapshot is not coming


class Pairer:
    """Joins the two halves of a snapshot, which travel on different topics."""

    def __init__(self):
        self.pending: dict[bytes, dict[str, bytes]] = {}

    def add(self, key: bytes, kind: str, value: bytes) -> None:
        self.pending.setdefault(key, {})[kind] = value

    def store_ready(self, pipe, m: Metrics) -> int:
        """Store every complete snapshot, oldest first, and give up on halves whose partner is not coming."""
        done = n = 0
        for key in sorted(k for k, v in self.pending.items() if len(v) == 2):
            rows = store_snapshot(pipe, m, key, self.pending.pop(key))
            done, n = max(done, int(key)), n + 1
            log.info("snapshot %s: %d new positions", key.decode(), rows)
        for key in [k for k in self.pending if int(k) < done - ORPHAN_AFTER_S]:
            log.warning("snapshot %s: only the %s half arrived; dropped", key.decode(), *self.pending.pop(key))
            m.orphans.inc()
        return n


def consume(a) -> None:
    from kafka import KafkaConsumer

    db, pipe = _open_pipeline(a)
    m = metrics()
    if a.metrics_port:
        from prometheus_client import start_http_server
        start_http_server(a.metrics_port)
    # The table has a single writer, so this is always the same group member: a static id lets a restarted
    # consumer take its partitions back at once instead of waiting for the dead one to time out.
    c = KafkaConsumer(a.topic_vp, a.topic_tu, bootstrap_servers=a.bootstrap, group_id=a.group,
                      group_instance_id=f"{a.group}-writer", enable_auto_commit=False, auto_offset_reset="earliest",
                      max_partition_fetch_bytes=16 * 1024 * 1024, fetch_max_bytes=64 * 1024 * 1024)
    stop = _stop_flag()
    pairs = Pairer()
    idle_since = time.time()
    while not stop["v"]:
        batch = c.poll(timeout_ms=1000)
        if not batch:
            if not c.assignment():
                idle_since = time.time()  # still joining the group: that is not idleness
            if a.exit_when_idle and time.time() - idle_since > a.exit_when_idle:
                break
            continue
        idle_since = time.time()
        for msgs in batch.values():
            for msg in msgs:
                pairs.add(msg.key, "vp" if msg.topic == a.topic_vp else "tu", msg.value)
        pairs.store_ready(pipe, m)
        if not pairs.pending:
            c.commit()  # everything polled so far is durable in GhostDB's WAL
    db.checkpoint()
    c.close()
    db.close()
    log.info("consumer done: %d rows (%d duplicate polls skipped)", pipe.rows_written, pipe.dupes)


def direct(a) -> None:
    db, pipe = _open_pipeline(a)
    stop = _stop_flag()
    t0, n = time.time(), 0
    for t, vp, tu in snapshots(a.replay, a.interval, a.speed):
        pipe.on_snapshot(vp, tu)
        n += 1
        if n % 50 == 0:
            log.info("%d snapshots, %d rows, %.0f rows/s", n, pipe.rows_written, pipe.rows_written / (time.time() - t0))
        if stop["v"]:
            break
    db.checkpoint()
    log.info("done: %d snapshots, %d rows (%d duplicate polls skipped)", n, pipe.rows_written, pipe.dupes)
    log.info("ghosts: %s", pipe.tracker.summary())
    db.close()


def main(argv=None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["produce", "consume", "direct"])
    ap.add_argument("--bootstrap", default="localhost:9092")
    ap.add_argument("--topic-vp", default=TOPIC_VP)
    ap.add_argument("--topic-tu", default=TOPIC_TU)
    ap.add_argument("--group", default="ghostdb-writer")
    ap.add_argument("--db", default=str(DATA / "ghostdb"))
    ap.add_argument("--store", default=str(DATA / "ghostbus.sqlite"))
    ap.add_argument("--replay", action="store_true", help="replay data/raw instead of polling live")
    ap.add_argument("--speed", type=float, default=0, help="replay speed-up (0 = as fast as possible)")
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--exit-when-idle", type=float, default=0, help="consumer: exit after N idle seconds")
    ap.add_argument("--metrics-port", type=int, default=0, help="consumer: serve Prometheus metrics on this port")
    a = ap.parse_args(argv)
    {"produce": produce, "consume": consume, "direct": direct}[a.mode](a)


if __name__ == "__main__":
    main(sys.argv[1:])
