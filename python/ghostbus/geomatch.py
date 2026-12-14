"""Map-matching in PostGIS, cross-checked with GeoPandas/Shapely and the online matcher.

Pipeline (all distances in metres, UTM zone 10N / EPSG:32610):
  1. GeoPandas + Shapely build one LineString per GTFS shape from shapes.parquet and
     load them into PostGIS with a GiST index.
  2. Deduplicated positions (dbt stg_positions) are loaded and joined to their trip's
     shape: ST_Distance gives the off-shape distance, ST_LineLocatePoint the position
     along the route.
  3. Positions within SNAP_M of the shape are on it; SNAP_M..REJECT_M are snapped onto
     the shape (ST_LineInterpolatePoint); beyond REJECT_M they are rejected as off-route
     (detours, layovers, deadheads, bad fixes).
  4. Global nearest-point matching is ambiguous on loops and out-and-back shapes. A
     window function finds positions that jump backwards along the trip; those are
     re-matched inside a window ahead of the previous position (ST_LineSubstring).
  5. GeoPandas recomputes off-shape distance for a sample (must agree with PostGIS) and
     the online matcher in geo.py is compared position by position.

  python -m ghostbus.geomatch [--dsn ...] [--sample 50000]
Writes data/eval/geomatch.json.
"""
from __future__ import annotations

import argparse
import io
import json
import time

import duckdb
import geopandas as gpd
import numpy as np
import pandas as pd
import psycopg
from shapely.geometry import LineString

from . import DATA

DSN = "host=localhost port=54330 user=ghost password=ghost dbname=ghostbus"
UTM = 32610
SNAP_M = 20.0     # typical urban GPS error; closer than this counts as on the shape
REJECT_M = 150.0  # farther than this is off-route, not GPS noise
BACKWARD_FRAC = 0.02  # a jump back of >2 % of the route is a matching error, not noise
WINDOW_AHEAD = 0.25   # re-match within the next quarter of the route


def shapes_gdf() -> gpd.GeoDataFrame:
    s = pd.read_parquet(DATA / "lake" / "static" / "shapes.parquet")
    s = s.sort_values(["shape_id", "shape_pt_sequence"])
    lines = s.groupby("shape_id").apply(
        lambda g: LineString(np.c_[g.shape_pt_lon.to_numpy(), g.shape_pt_lat.to_numpy()]) if len(g) > 1 else None,
        include_groups=False)
    g = gpd.GeoDataFrame({"shape_id": lines.index}, geometry=list(lines.values), crs=4326).dropna()
    return g


def positions_df(duckdb_path=DATA / "dbt" / "ghostbus.duckdb") -> pd.DataFrame:
    c = duckdb.connect(str(duckdb_path), read_only=True)
    return c.sql("""
        select row_number() over () as id, p.vehicle, p.trip_id, p.start_date, p.vehicle_ts, p.lat, p.lon, t.shape_id
        from stg_positions p join stg_trips t using (trip_id)
        where p.trip_id is not null and t.shape_id is not null""").df()


def _copy(cur, table: str, df: pd.DataFrame) -> None:
    buf = io.StringIO()
    df.to_csv(buf, index=False, header=False, na_rep="\\N")
    buf.seek(0)
    with cur.copy(f"COPY {table} FROM STDIN WITH (FORMAT csv, NULL '\\N')") as cp:
        cp.write(buf.read())


def load(conn, shapes: gpd.GeoDataFrame, pos: pd.DataFrame) -> None:
    cur = conn.cursor()
    cur.execute("CREATE EXTENSION IF NOT EXISTS postgis")
    cur.execute("DROP TABLE IF EXISTS route_shapes, positions, matched CASCADE")
    cur.execute("CREATE TABLE route_shapes (shape_id text PRIMARY KEY, wkt text)")
    _copy(cur, "route_shapes", pd.DataFrame({"shape_id": shapes.shape_id, "wkt": shapes.geometry.to_wkt()}))
    cur.execute(f"""
        ALTER TABLE route_shapes ADD COLUMN geom_m geometry(LineString, {UTM});
        UPDATE route_shapes SET geom_m = ST_Transform(ST_GeomFromText(wkt, 4326), {UTM});
        ALTER TABLE route_shapes DROP COLUMN wkt;
        CREATE INDEX ON route_shapes USING gist (geom_m);""")
    cur.execute("""CREATE TABLE positions (id bigint PRIMARY KEY, vehicle text, trip_id text, start_date text,
                   vehicle_ts bigint, lat float8, lon float8, shape_id text)""")
    _copy(cur, "positions", pos[["id", "vehicle", "trip_id", "start_date", "vehicle_ts", "lat", "lon", "shape_id"]])
    cur.execute(f"""
        ALTER TABLE positions ADD COLUMN geom_m geometry(Point, {UTM});
        UPDATE positions SET geom_m = ST_Transform(ST_SetSRID(ST_MakePoint(lon, lat), 4326), {UTM});
        CREATE INDEX ON positions USING gist (geom_m);
        CREATE INDEX ON positions (start_date, trip_id, vehicle_ts);
        ANALYZE positions; ANALYZE route_shapes;""")
    conn.commit()


MATCH_SQL = f"""
-- 1) nearest point on the trip's own shape (spatial join on shape_id)
CREATE TABLE matched AS
SELECT p.id, p.trip_id, p.start_date, p.vehicle_ts, p.shape_id,
       ST_Distance(p.geom_m, s.geom_m)        AS off_m,
       ST_LineLocatePoint(s.geom_m, p.geom_m) AS frac,
       ST_Length(s.geom_m)                    AS shape_len_m
FROM positions p JOIN route_shapes s USING (shape_id);

-- 2) backwards jumps along the trip (window function over each trip's positions)
ALTER TABLE matched ADD COLUMN prev_frac float8, ADD COLUMN backward boolean;
WITH w AS (
  SELECT id, max(frac) OVER (PARTITION BY start_date, trip_id ORDER BY vehicle_ts
                             ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_frac
  FROM matched WHERE off_m <= {REJECT_M})
UPDATE matched m SET prev_frac = w.prev_frac,
                     backward = w.prev_frac IS NOT NULL AND m.frac < w.prev_frac - {BACKWARD_FRAC}
FROM w WHERE w.id = m.id;

-- 3) re-match backwards jumps inside a window ahead of the furthest point reached so far
ALTER TABLE matched ADD COLUMN frac_w float8, ADD COLUMN off_w float8;
WITH win AS (
  SELECT m.id, p.geom_m AS pt,
         greatest(0.0, m.prev_frac - 0.005)        AS lo,
         least(1.0, m.prev_frac + {WINDOW_AHEAD})  AS hi,
         s.geom_m AS line
  FROM matched m JOIN positions p USING (id) JOIN route_shapes s ON s.shape_id = m.shape_id
  WHERE m.backward AND m.prev_frac < 0.995),
sub AS (SELECT id, pt, lo, hi, ST_LineSubstring(line, lo, hi) AS g FROM win)
UPDATE matched m SET frac_w = sub.lo + ST_LineLocatePoint(sub.g, sub.pt) * (sub.hi - sub.lo),
                     off_w  = ST_Distance(sub.g, sub.pt)
FROM sub WHERE sub.id = m.id;
"""

SUMMARY_SQL = f"""
SELECT count(*)                                                    AS positions,
       count(*) FILTER (WHERE off_m <= {SNAP_M})                   AS on_shape,
       count(*) FILTER (WHERE off_m > {SNAP_M} AND off_m <= {REJECT_M}) AS snapped,
       count(*) FILTER (WHERE off_m > {REJECT_M})                  AS rejected_off_route,
       count(*) FILTER (WHERE backward)                            AS backward_jumps,
       count(*) FILTER (WHERE backward AND off_w <= {REJECT_M})    AS backward_fixed_by_window,
       percentile_cont(0.5)  WITHIN GROUP (ORDER BY off_m)         AS off_p50_m,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY off_m)         AS off_p95_m
FROM matched
"""


def crosscheck(conn, shapes: gpd.GeoDataFrame, pos: pd.DataFrame, n: int, seed: int = 7) -> dict:
    """Recompute off-shape distance with GeoPandas/Shapely, and along-route position with
    the online matcher (geo.Polyline), on a random sample; compare with PostGIS."""
    from .geo import Polyline

    sample = pos.sample(min(n, len(pos)), random_state=seed)
    pts = gpd.GeoDataFrame(sample, geometry=gpd.points_from_xy(sample.lon, sample.lat), crs=4326).to_crs(UTM)
    lines = shapes.set_index("shape_id").to_crs(UTM).geometry
    gp_off = np.array([pt.distance(lines[sid]) for pt, sid in zip(pts.geometry, pts.shape_id)])
    db = pd.read_sql("SELECT id, off_m, frac, shape_len_m FROM matched WHERE id = ANY(%s)", conn,
                     params=(sample.id.tolist(),)).set_index("id").loc[sample.id]
    diff = np.abs(gp_off - db.off_m.to_numpy())
    # online matcher: global projection, same as PostGIS's nearest point
    raw = pd.read_parquet(DATA / "lake" / "static" / "shapes.parquet").sort_values(["shape_id", "shape_pt_sequence"])
    polys = {sid: Polyline(g.shape_pt_lat.to_numpy(), g.shape_pt_lon.to_numpy()) for sid, g in raw.groupby("shape_id")
             if sid in set(sample.shape_id)}
    along_py = np.array([polys[sid].project(la, lo)[0] for la, lo, sid in zip(sample.lat, sample.lon, sample.shape_id)])
    along_pg = (db.frac * db.shape_len_m).to_numpy()
    # compare as a share of route length: the two use different projections (equirectangular vs UTM)
    rel = np.abs(along_py / np.array([polys[s].length for s in sample.shape_id]) - db.frac.to_numpy())
    ok = db.off_m.to_numpy() <= REJECT_M
    return {"sample": int(len(sample)),
            "geopandas_vs_postgis_off_m_p99": round(float(np.percentile(diff, 99)), 3),
            "geopandas_vs_postgis_within_1m_pct": round(100 * float((diff <= 1.0).mean()), 2),
            "online_vs_postgis_along_within_1pct_route_pct": round(100 * float((rel[ok] <= 0.01).mean()), 2),
            "online_vs_postgis_along_median_m": round(float(np.median(np.abs(along_py - along_pg)[ok])), 1)}


def run(dsn: str = DSN, sample: int = 50_000) -> dict:
    t0 = time.time()
    shapes, pos = shapes_gdf(), positions_df()
    with psycopg.connect(dsn) as conn:
        load(conn, shapes, pos)
        t1 = time.time()
        conn.execute(MATCH_SQL)
        conn.commit()
        t2 = time.time()
        row = conn.execute(SUMMARY_SQL).fetchone()
        cols = ["positions", "on_shape", "snapped", "rejected_off_route", "backward_jumps",
                "backward_fixed_by_window", "off_p50_m", "off_p95_m"]
        s = dict(zip(cols, row))
        off = s["snapped"] + s["rejected_off_route"]
        out = {
            **{k: (round(float(v), 1) if isinstance(v, float) else int(v)) for k, v in s.items()},
            "off_shape_pct": round(100 * off / s["positions"], 2),
            "snapped_pct_of_all": round(100 * s["snapped"] / s["positions"], 2),
            "corrected_pct_of_off_shape": round(100 * s["snapped"] / max(off, 1), 1),
            "backward_fixed_pct": round(100 * s["backward_fixed_by_window"] / max(s["backward_jumps"], 1), 1),
            "shapes": int(len(shapes)),
            "thresholds_m": {"snap": SNAP_M, "reject": REJECT_M},
            "load_s": round(t1 - t0, 1), "match_s": round(t2 - t1, 1),
            "crosscheck": crosscheck(conn, shapes, pos, sample),
        }
    (DATA / "eval").mkdir(parents=True, exist_ok=True)
    (DATA / "eval" / "geomatch.json").write_text(json.dumps(out, indent=1))
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--sample", type=int, default=50_000)
    a = ap.parse_args(argv)
    print(json.dumps(run(a.dsn, a.sample), indent=1))


if __name__ == "__main__":
    main()
