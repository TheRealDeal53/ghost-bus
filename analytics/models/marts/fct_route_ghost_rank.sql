-- Routes ranked by ghost rate, with each route's share of all ghosts and a running total
-- (window functions over the per-route aggregate).
with r as (
    select route_name,
           count(*) filter (where observable)        as observable_trips,
           count(*) filter (where outcome = 'ghost') as ghosts
    from {{ ref('fct_trip_outcomes') }}
    group by route_name
    having count(*) filter (where observable) >= 5
)
select
    route_name, observable_trips, ghosts,
    ghosts / observable_trips                                             as ghost_rate,
    rank() over (order by ghosts / observable_trips desc, ghosts desc)    as rate_rank,
    ghosts / nullif(sum(ghosts) over (), 0)                               as share_of_ghosts,
    sum(ghosts) over (order by ghosts desc, route_name rows unbounded preceding)
        / nullif(sum(ghosts) over (), 0)                                  as cumulative_share
from r
order by rate_rank
