-- A ghost was still being predicted after its start + grace, and predicted before it started.
select trip_key from {{ ref('fct_trip_outcomes') }}
where outcome = 'ghost'
  and (last_pred_ts < sched_start + {{ var('grace_s') }} - 60 or first_pred_ts > sched_start)
