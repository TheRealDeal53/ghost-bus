"""Ingest service.

  produce   poll the live GTFS-rt feeds every 30 s (or --replay the raw archive)
            and publish raw protobuf snapshots to Kafka
  consume   Kafka consumer group: pair each snapshot's TripUpdates and
            VehiclePositions, enrich, append to GhostDB, track ghost trips
  direct    same pipeline without a broker (live or --replay)

Topics carry the raw protobuf bytes keyed by snapshot time, so consumers are
replayable and the producer stays dumb. Offsets are committed only after the
rows are in GhostDB (at-least-once); the consumer de-duplicates by
(vehicle, report time), so redelivery does not create duplicate rows.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time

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


def consume(a) -> None:
    from kafka import KafkaConsumer

    db, pipe = _open_pipeline(a)
    c = KafkaConsumer(TOPIC_VP, TOPIC_TU, bootstrap_servers=a.bootstrap, group_id=a.group,
                      enable_auto_commit=False, auto_offset_reset="earliest",
                      max_partition_fetch_bytes=16 * 1024 * 1024, fetch_max_bytes=64 * 1024 * 1024)
    stop = _stop_flag()
    pending: dict[bytes, dict[str, bytes]] = {}
    idle_since = time.time()
    while not stop["v"]:
        batch = c.poll(timeout_ms=1000)
        if not batch:
            if a.exit_when_idle and time.time() - idle_since > a.exit_when_idle:
                break
            continue
        idle_since = time.time()
        for tp, msgs in batch.items():
            for m in msgs:
                pending.setdefault(m.key, {})["vp" if m.topic == TOPIC_VP else "tu"] = m.value
        for key in sorted(k for k, v in pending.items() if len(v) == 2):
            v = pending.pop(key)
            n = pipe.on_snapshot(v["vp"], v["tu"])
            log.info("snapshot %s: %d new positions", key.decode(), n)
        if not pending:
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
    ap.add_argument("--group", default="ghostdb-writer")
    ap.add_argument("--db", default=str(DATA / "ghostdb"))
    ap.add_argument("--store", default=str(DATA / "ghostbus.sqlite"))
    ap.add_argument("--replay", action="store_true", help="replay data/raw instead of polling live")
    ap.add_argument("--speed", type=float, default=0, help="replay speed-up (0 = as fast as possible)")
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--exit-when-idle", type=float, default=0, help="consumer: exit after N idle seconds")
    a = ap.parse_args(argv)
    {"produce": produce, "consume": consume, "direct": direct}[a.mode](a)


if __name__ == "__main__":
    main(sys.argv[1:])
