-- Every trip the official TripUpdates feed predicted, with its scheduled window.
with p as (
    select
        start_date as service_date,
        trip_id,
        any_value(route_id)              as route_id,
        arg_max(vehicle, receipt_ts)     as vehicle,
        min(receipt_ts)                  as first_pred_ts,
        max(receipt_ts)                  as last_pred_ts,
        bool_or(canceled)                as canceled,
        count(*)                         as n_pred_snapshots
    from {{ ref('stg_trip_updates') }}
    group by all
)
select
    p.*,
    t.route_name,
    cast({{ service_day_origin('p.service_date') }} + tt.start_s as bigint) as sched_start,
    cast({{ service_day_origin('p.service_date') }} + tt.end_s as bigint)   as sched_end
from p
join {{ ref('int_trip_times') }} tt using (trip_id)
left join {{ ref('stg_trips') }} t using (trip_id)
