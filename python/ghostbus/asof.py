"""Replay one route as it was at a past moment, from the retained raw snapshots.

Rebuilds exactly what Ghost Bus knew at time T (nothing after T is read): every bus
on the route, where it was map-matched, how late it was, the official and Ghost Bus
ETAs for its next stops, and which predicted trips had already become ghosts. The
same input always gives the same output, so any number or rider complaint can be
re-examined later.

  ghostbus asof --route 7 --at "2026-12-01 17:30"            # local Seattle time
  ghostbus asof --route "E Line" --at 1796173800 --json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

from . import TZ
from .ghosts import GhostTracker
from .gtfs_static import GTFS
from .predict import Predictor
from .realtime import archive_snapshots, iter_archive, parse_trip_updates, parse_vehicle_positions
from .store import Store

WARMUP_S = 3 * 3600  # long enough to have watched any trip running at T from its start


def parse_at(s: str) -> int:
    if s.isdigit():
        return int(s)
    return int(dt.datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(TZ)).timestamp())


def route_ids(gtfs: GTFS, route: str) -> set[str]:
    return {rid for rid, name in gtfs.route_name.items()
            if rid == route or str(name).lower() == route.lower()}


def replay_at(route: str, at: int, gtfs: GTFS | None = None) -> dict:
    gtfs = gtfs or GTFS()
    rids = route_ids(gtfs, route)
    if not rids:
        raise SystemExit(f"unknown route {route!r}")
    stamps = archive_snapshots(start=at - WARMUP_S, end=at)
    if not stamps:
        raise SystemExit("no archived snapshots before that time")
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "asof.sqlite")
        tracker = GhostTracker(gtfs, store)
        pred = Predictor(gtfs)
        last_seen: dict[str, int] = {}
        vps, tps, t_last = [], [], None
        for t, vpb, tub in iter_archive(start=at - WARMUP_S, end=at):
            vh, vps = parse_vehicle_positions(vpb)
            th, tps = parse_trip_updates(tub)
            tracker.on_predictions(th, tps)
            tracker.on_positions(vh, vps)
            for v in vps:
                if last_seen.get(v.vehicle) != v.ts:
                    last_seen[v.vehicle] = v.ts
                    if v.trip_id:
                        pred.observe(v)
            tracker.evaluate(vh)
            t_last = vh
        ghosts = [g for g in tracker.evaluate(t_last) if g["route_id"] in rids]
        latest_tu = {p.trip_id: p for p in tps}
        buses = []
        for v in vps:
            if v.route_id not in rids:
                continue
            st = pred.trips.get(v.trip_id)
            p = pred.predict_trip(v.trip_id, t_last) if st is not None else None
            tp = latest_tu.get(v.trip_id)
            nxt = []
            if p is not None:
                off = {s.seq: s.arr for s in tp.stops if s.arr} if tp else {}
                for j in range(min(3, len(p["stop_seq"]))):
                    seq = int(p["stop_seq"][j])
                    nxt.append({"stop_id": str(p["stop_id"][j]), "stop_seq": seq,
                                "ghostbus_eta": int(p["eta"][j]), "official_eta": off.get(seq)})
            buses.append({"vehicle": v.vehicle, "trip_id": v.trip_id, "lat": v.lat, "lon": v.lon, "report_ts": v.ts,
                          "report_age_s": t_last - v.ts,
                          "along_route_m": None if st is None or st.s is None else round(st.s),
                          "lateness_s": None if st is None or st.kf is None else round(float(st.kf.x[0])),
                          "next_stops": nxt})
        buses.sort(key=lambda b: (b["lateness_s"] is None, -(b["lateness_s"] or 0)))
        return {"route": route, "route_ids": sorted(rids), "asked_at": at, "feed_time": t_last,
                "snapshots_replayed": len(stamps), "buses": buses,
                "ghosts": [{"trip_id": g["trip_id"], "sched_start": g["sched_start"], "confirmed": bool(g["confirmed"])}
                           for g in ghosts]}


def _fmt(ts) -> str:
    return "-" if ts is None else dt.datetime.fromtimestamp(ts, ZoneInfo(TZ)).strftime("%H:%M:%S")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route", required=True)
    ap.add_argument("--at", required=True, help="epoch seconds or local time, e.g. '2026-12-01 17:30'")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    r = replay_at(a.route, parse_at(a.at))
    if a.json:
        print(json.dumps(r, indent=1))
        return
    print(f"route {r['route']} as of {_fmt(r['feed_time'])} ({r['snapshots_replayed']} snapshots replayed)")
    for b in r["buses"]:
        late = "?" if b["lateness_s"] is None else f"{b['lateness_s'] / 60:+.1f} min"
        n = b["next_stops"][0] if b["next_stops"] else None
        eta = f"next stop {n['stop_id']}: ours {_fmt(n['ghostbus_eta'])} / official {_fmt(n['official_eta'])}" if n else ""
        print(f"  bus {b['vehicle']:>6} trip {b['trip_id']:>10}  {late:>10}  {eta}")
    for g in r["ghosts"]:
        print(f"  GHOST trip {g['trip_id']} (scheduled {_fmt(g['sched_start'])}{', confirmed' if g['confirmed'] else ''})")


if __name__ == "__main__":
    main()
