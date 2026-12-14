select sched_hour,
       count(*) filter (where observable)        as observable_trips,
       count(*) filter (where outcome = 'ghost') as ghosts,
       count(*) filter (where outcome = 'ghost') / nullif(count(*) filter (where observable), 0) as ghost_rate
from {{ ref('fct_trip_outcomes') }}
group by sched_hour
order by sched_hour
