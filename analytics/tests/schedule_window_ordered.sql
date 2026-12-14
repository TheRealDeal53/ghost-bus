select trip_id from {{ ref('int_predicted_trips') }} where sched_end < sched_start
