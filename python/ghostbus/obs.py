"""Structured logs and a small error tracker for the live site. No dependencies and no outside service.

Every log line is one JSON object on stdout, so any log viewer can filter it by field:

  {"t": "2026-12-26T18:51:14Z", "level": "error", "event": "unhandled", "request": "sfo1::x7", "path": "/api/trip", "error": "KeyError", ...}

Errors are also grouped by what broke and where, and counted per day. The counts are shared between serverless instances
through the platform's cache, so /api/errors can answer "is anything failing?" without a log search. Paths are route templates
and never contain what a rider typed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
import threading
import time
import traceback

KEEP = 40            # different errors remembered per day; the rest are still logged
SHARE_EVERY_S = 30   # at most one write to the shared cache per instance in this time
_lock = threading.Lock()


def log(level: str, event: str, **fields) -> None:
    line = {"t": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "level": level, "event": event, **{k: v for k, v in fields.items() if v is not None}}
    print(json.dumps(line, default=str, ensure_ascii=False), file=sys.stdout, flush=True)


def where(e: BaseException) -> str:
    """The deepest line of our own code in the traceback, as file:line."""
    frames = traceback.extract_tb(e.__traceback__)
    ours = [f for f in frames if "site-packages" not in f.filename and "/lib/python" not in f.filename] or frames
    return f"{ours[-1].filename.rsplit('/', 1)[-1]}:{ours[-1].lineno}" if ours else "?"


class Errors:
    """{group: {n, kind, where, first, last}} for each day, merged with what other instances have counted."""

    def __init__(self, cache=lambda: None, clock=time.time):
        self.cache, self.clock, self.new, self.shared_at, self.total = cache, clock, {}, 0.0, {}

    def day(self) -> str:
        return dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc).strftime("%Y%m%d")

    @staticmethod
    def merge(a: dict, b: dict) -> dict:
        out = {k: dict(v) for k, v in a.items()}
        for k, v in b.items():
            o = out.get(k)
            out[k] = {**v, "n": o["n"] + v["n"], "first": min(o["first"], v["first"]), "last": max(o["last"], v["last"])} if o else dict(v)
        return dict(sorted(out.items(), key=lambda x: -x[1]["last"])[:KEEP])

    def add(self, source: str, kind: str, at: str) -> str:
        """Count one error; returns its group, which is also in the log line."""
        group, now = hashlib.sha256(f"{source}|{kind}|{at}".encode()).hexdigest()[:10], int(self.clock())
        with _lock:
            day = self.day()
            self.new[day] = self.merge(self.new.get(day, {}), {group: {"n": 1, "source": source, "kind": kind[:80], "where": at[:80], "first": now, "last": now}})
        self.share()
        return group

    def share(self, force: bool = False) -> None:
        """Add this instance's new counts to the shared ones. A failure here must never fail a request."""
        with _lock:
            if not self.new or (not force and self.clock() - self.shared_at < SHARE_EVERY_S):
                return
            self.shared_at, new, self.new = self.clock(), self.new, {}
        try:
            c = self.cache()
            for day, d in new.items():
                self.total[day] = self.merge((c.get(f"errors-{day}") or {}) if c else self.total.get(day, {}), d)
                if c:
                    c.set(f"errors-{day}", self.total[day], {"ttl": 8 * 86400})
        except Exception as e:
            log("warning", "errors_not_shared", error=type(e).__name__)
            with _lock:
                for day, d in new.items():
                    self.new[day] = self.merge(self.new.get(day, {}), d)

    def report(self, days: int = 2) -> dict:
        """Server errors with where they happened. For riders' browsers only how many: that text comes from outside."""
        self.share(force=True)
        out = {}
        for k in range(days):
            day = dt.datetime.fromtimestamp(self.clock() - 86400 * k, dt.timezone.utc).strftime("%Y%m%d")
            try:
                c = self.cache()
                d = (c.get(f"errors-{day}") or {}) if c else self.total.get(day, {})
            except Exception:
                d = self.total.get(day, {})
            out[day] = {"server": [{"group": g, **{x: v[x] for x in ("n", "kind", "where", "first", "last")}} for g, v in d.items() if v["source"] == "server"],
                        "browser": sum(v["n"] for v in d.values() if v["source"] == "browser")}
        return out
