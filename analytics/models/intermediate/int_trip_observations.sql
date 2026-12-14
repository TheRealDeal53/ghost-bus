-- What vehicles actually reported on each trip, including the longest silence mid-trip.
with pos as (
    select start_date as service_date, trip_id, vehicle, vehicle_ts,
           vehicle_ts - lag(vehicle_ts) over (partition by start_date, trip_id order by vehicle_ts) as gap_s
    from {{ ref('stg_positions') }}
    where trip_id is not null and start_date is not null
)
select service_date, trip_id,
       min(vehicle_ts) as first_seen, max(vehicle_ts) as last_seen,
       count(*) as n_positions, coalesce(max(gap_s), 0) as max_gap_s,
       count(distinct vehicle) as n_vehicles
from pos
group by all
