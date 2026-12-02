"""MCP server exposing Ghost Bus to agents (stdio transport).

A thin adapter over the rider service's HTTP API (GHOSTBUS_API, default
http://127.0.0.1:8000), so agents get read-only access to the time-series DB,
ghost trips, incidents, predictions and explanations without touching the
single-writer database process.
"""
from __future__ import annotations

import json
import os

import requests
from mcp.server.fastmcp import FastMCP

API = os.environ.get("GHOSTBUS_API", "http://127.0.0.1:8000")
mcp = FastMCP("ghostbus")


def _get(path: str, **params):
    r = requests.get(API + path, params={k: v for k, v in params.items() if v is not None}, timeout=30)
    r.raise_for_status()
    return r.json()


@mcp.tool()
def find_stop(query: str) -> str:
    """Search King County Metro stops by name (e.g. '3rd Ave & Pike'). Returns stop ids, best match first.
    Several stops can share a name (one per side of the street or bay); unless the rider named a
    direction, call arrivals with the first stop_id rather than asking which one."""
    return json.dumps(_get("/stops", q=query, limit=8))


@mcp.tool()
def arrivals(stop_id: str) -> str:
    """Upcoming arrivals at a stop: our prediction, the official app's prediction, whether
    the trip is a likely ghost, and a plain-language reason for any delay."""
    return json.dumps(_get("/arrivals", stop_id=stop_id))


@mcp.tool()
def explain_trip(trip_id: str) -> str:
    """Why a specific trip is late or missing: ranked causes (missing trip, crash/blocked lane,
    congestion, bunching, late start) with evidence."""
    return json.dumps(_get(f"/explain/{trip_id}"))


@mcp.tool()
def trip_predictions(trip_id: str) -> str:
    """Per-stop arrival predictions for one trip with uncertainty, lateness and its trend."""
    return json.dumps(_get(f"/trips/{trip_id}"))


@mcp.tool()
def late_buses(min_delay_minutes: int = 5, route: str | None = None) -> str:
    """Buses currently running at least `min_delay_minutes` late, optionally for one route (e.g. 'E Line', '7')."""
    return json.dumps(_get("/late", min_delay_s=min_delay_minutes * 60, route=route))


@mcp.tool()
def ghost_trips(route: str | None = None, date: str | None = None) -> str:
    """Ghost trips (predicted by the official feed but never ran) for a service date (YYYYMMDD), plus a daily summary."""
    d = _get("/ghosts", route=route, date=date)
    by_route: dict[str, int] = {}
    for g in d.get("ghosts", []):
        name = g.get("route") or g.get("route_id")
        by_route[name] = by_route.get(name, 0) + 1
    # per-route counts first: the answer most riders want, and easy for small models to read
    return json.dumps({"date": d.get("date"), "ghosts_by_route": by_route, **d})


@mcp.tool()
def incidents(active_only: bool = True) -> str:
    """Incidents detected on public traffic cameras (stalled vehicles, blocked bus lanes, congestion)."""
    return json.dumps(_get("/incidents", active=active_only))


@mcp.tool()
def query_positions(sql: str) -> str:
    """Run a read-only GhostQL query over the vehicle-position history.
    Table: positions(ts, vehicle, route, trip, lat, lon, speed, bearing, delay, stop_seq).
    route/trip/vehicle are GTFS ids (strings); ts is epoch ms; delay is seconds late.
    Example: SELECT route, avg(delay), count_distinct(vehicle) FROM positions
             WHERE ts > now() - 1h GROUP BY route ORDER BY avg(delay) DESC LIMIT 10"""
    r = requests.post(API + "/query", json={"sql": sql}, timeout=60)
    if r.status_code != 200:
        return json.dumps({"error": r.json().get("detail", r.text)})
    d = r.json()
    return json.dumps({"columns": d["columns"], "rows": d["rows"][:200], "stats": d["stats"]})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
