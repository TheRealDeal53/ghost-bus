-- Ghost trips per service day, over trips we could fully observe.
select
    service_date,
    count(*) filter (where observable)                                  as observable_trips,
    count(*) filter (where outcome = 'ghost')                           as ghosts,
    count(distinct route_name) filter (where outcome = 'ghost')         as ghost_routes,
    count(*) filter (where outcome = 'untracked_vehicle')               as untracked_vehicle,
    count(*) filter (where outcome = 'late_start')                      as late_start,
    count(*) filter (where outcome = 'late_appeared')                   as late_appeared,
    count(*) filter (where outcome = 'announced_cancellation')          as announced_cancellations,
    count(*) filter (where outcome = 'ghost') / nullif(count(*) filter (where observable), 0) as ghost_rate
from {{ ref('fct_trip_outcomes') }}
group by service_date
order by service_date
