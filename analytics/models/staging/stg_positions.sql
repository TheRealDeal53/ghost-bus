-- Deduplicated vehicle reports in event time.
--   * a report is identified by (vehicle, vehicle_ts); repeats across polls are collapsed
--     to the first receipt
--   * (0, 0) fixes are dropped (no GPS lock)
--   * out_of_order: the report's event time is older than one already received for that
--     vehicle, i.e. it arrived late
with ranked as (
    select
        *,
        row_number() over (partition by vehicle, vehicle_ts order by receipt_ts) as copy_rank,
        count(*)     over (partition by vehicle, vehicle_ts)                     as copies
    from {{ ref('stg_positions_raw') }}
    where not (lat = 0 and lon = 0)
)
select
    receipt_ts, header_ts, vehicle_ts, vehicle,
    nullif(trip_id, '') as trip_id, nullif(route_id, '') as route_id, nullif(start_date, '') as start_date,
    direction, lat, lon, bearing, speed, stop_seq, stop_id, status, skew_s, copies,
    coalesce(vehicle_ts < max(vehicle_ts) over (
        partition by vehicle order by receipt_ts, vehicle_ts
        rows between unbounded preceding and 1 preceding), false) as out_of_order
from ranked
where copy_rank = 1
