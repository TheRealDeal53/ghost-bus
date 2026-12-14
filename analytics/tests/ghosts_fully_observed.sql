-- A ghost's scheduled window must lie inside one fresh observation window.
select trip_key from {{ ref('fct_trip_outcomes') }} o
where outcome = 'ghost' and not exists (
    select 1 from {{ ref('int_observation_windows') }} w
    where w.window_start <= o.sched_start and w.window_end >= o.sched_end + {{ var('confirm_after_end_s') }})
