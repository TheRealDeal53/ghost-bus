-- Islands of continuous, fresh feed coverage (gaps-and-islands with window functions).
-- A trip can only be judged a ghost if its whole scheduled window sits inside one island;
-- otherwise "no bus seen" might just be our own collection gap or a stale feed.
with fresh as (
    select receipt_ts,
           case when receipt_ts - lag(receipt_ts) over (order by receipt_ts) <= {{ var('island_gap_s') }}
                then 0 else 1 end as starts_island
    from {{ ref('stg_snapshots') }}
    where not vp_stale
),
numbered as (
    select receipt_ts, sum(starts_island) over (order by receipt_ts) as island
    from fresh
)
select island, min(receipt_ts) as window_start, max(receipt_ts) as window_end,
       count(*) as n_snapshots, max(receipt_ts) - min(receipt_ts) as seconds
from numbered
group by island
