"""SQLite side-store for derived events (trip tracking, ghost trips, camera
incidents). The high-volume position history lives in GhostDB."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from . import DATA

SCHEMA = """
CREATE TABLE IF NOT EXISTS trip_pred (
  service_date TEXT, trip_id TEXT, route_id TEXT, vehicle TEXT,
  first_pred_ts INTEGER, last_pred_ts INTEGER, canceled INTEGER DEFAULT 0,
  sched_start INTEGER, sched_end INTEGER,
  PRIMARY KEY (service_date, trip_id));
CREATE TABLE IF NOT EXISTS trip_obs (
  service_date TEXT, trip_id TEXT, vehicle TEXT, first_vp_ts INTEGER, last_vp_ts INTEGER, n INTEGER,
  PRIMARY KEY (service_date, trip_id));
CREATE TABLE IF NOT EXISTS vehicle_last (vehicle TEXT PRIMARY KEY, ts INTEGER, trip_id TEXT, lat REAL, lon REAL, speed REAL);
CREATE TABLE IF NOT EXISTS ghosts (
  service_date TEXT, trip_id TEXT, route_id TEXT, vehicle TEXT, kind TEXT,
  sched_start INTEGER, sched_end INTEGER, detected_ts INTEGER, resolved_ts INTEGER, confirmed INTEGER DEFAULT 0,
  PRIMARY KEY (service_date, trip_id));
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, camera_id TEXT, kind TEXT, lat REAL, lon REAL,
  start_ts INTEGER, end_ts INTEGER, confidence REAL, routes TEXT, details TEXT);
CREATE INDEX IF NOT EXISTS incidents_time ON incidents(start_ts, end_ts);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


class Store:
    def __init__(self, path: Path | str = DATA / "ghostbus.sqlite"):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        with self.conn() as c:
            c.executescript(SCHEMA)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
        return c

    def q(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.conn().execute(sql, args).fetchall()]

    def get_meta(self, k: str, default=None):
        r = self.conn().execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def set_meta(self, k: str, v) -> None:
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v)))
