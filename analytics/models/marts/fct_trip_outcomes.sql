-- One row per predicted trip: did it run, and if not, why.
--   ran                     a vehicle reported on it by start + grace
--   late_appeared           it ran, but first appeared after start + grace (we watched it start)
--   announced_cancellation  the agency marked it CANCELED (riders were told)
--   late_start              its bus was still on a previous trip at start + grace
--   untracked_vehicle       its bus sent GPS during the trip window but without a trip
--                           assignment: a telemetry gap, not a missing bus
--   ghost                   predicted to riders past start + grace, never seen, bus silent
--   dropped_from_feed       predictions stopped before start + grace (riders not misled)
--   unobservable            our own coverage or a stale feed broke the trip window
with c as (
    select p.*, o.first_seen, o.last_seen, coalesce(o.n_positions, 0) as n_positions, o.max_gap_s,
           p.sched_start + {{ var('grace_s') }} as check_ts
    from {{ ref('int_predicted_trips') }} p
    left join {{ ref('int_trip_observations') }} o using (service_date, trip_id)
),
assigned_vehicle_at_check as (
    -- where was the assigned bus at start + grace? (ASOF: its latest report before then)
    select c.service_date, c.trip_id, v.trip_id as vehicle_trip, v.vehicle_ts as vehicle_seen_ts
    from c
    asof left join {{ ref('stg_positions') }} v
      on c.vehicle = v.vehicle and c.check_ts >= v.vehicle_ts
    where c.vehicle is not null
),
untracked as (
    select c.service_date, c.trip_id, count(*) as untracked_positions
    from c
    join {{ ref('stg_positions') }} v
      on v.vehicle = c.vehicle and v.trip_id is null
     and v.vehicle_ts between c.sched_start and c.sched_end
    group by all
),
observable as (
    select c.service_date, c.trip_id
    from c
    join {{ ref('int_observation_windows') }} w
      on w.window_start <= c.sched_start
     and w.window_end >= c.sched_end + {{ var('confirm_after_end_s') }}
)
select
    c.service_date || ':' || c.trip_id as trip_key,
    c.service_date, c.trip_id, c.route_id, c.route_name, c.vehicle,
    c.sched_start, c.sched_end, c.first_pred_ts, c.last_pred_ts, c.canceled,
    c.first_seen, c.n_positions, c.max_gap_s,
    coalesce(u.untracked_positions, 0) as untracked_positions,
    (ob.trip_id is not null and c.first_pred_ts <= c.sched_start) as observable,
    case
        when c.canceled then 'announced_cancellation'
        when c.n_positions > 0 and c.first_seen <= c.check_ts then 'ran'
        when ob.trip_id is null or c.first_pred_ts > c.sched_start then 'unobservable'
        when c.n_positions > 0 then 'late_appeared'
        when c.last_pred_ts < c.check_ts - 60 then 'dropped_from_feed'
        when a.vehicle_trip is not null and a.vehicle_trip <> c.trip_id
             and c.check_ts - a.vehicle_seen_ts < {{ var('vehicle_active_s') }} then 'late_start'
        when coalesce(u.untracked_positions, 0) > 0 then 'untracked_vehicle'
        else 'ghost'
    end as outcome,
    hour(to_timestamp(c.sched_start)) as sched_hour
from c
left join assigned_vehicle_at_check a using (service_date, trip_id)
left join untracked u using (service_date, trip_id)
left join observable ob using (service_date, trip_id)
