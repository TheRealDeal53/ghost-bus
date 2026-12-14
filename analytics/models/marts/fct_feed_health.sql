-- Event time vs receipt time, duplicates, late (out-of-order) reports and stale feeds.
with raw as (select count(*) as raw_rows from {{ ref('stg_positions_raw') }}),
pos as (
    select count(*) as reports,
           count(*) filter (where out_of_order)                 as out_of_order,
           quantile_cont(skew_s, 0.5)                           as skew_p50_s,
           quantile_cont(skew_s, 0.95)                          as skew_p95_s,
           quantile_cont(skew_s, 0.99)                          as skew_p99_s,
           count(*) filter (where skew_s < 0)                   as from_future,
           count(*) filter (where skew_s > 300)                 as older_than_5min
    from {{ ref('stg_positions') }}
),
snap as (
    select count(*)                                             as snapshots,
           count(*) filter (where vp_stale)                     as stale_snapshots,
           count(*) filter (where vp_repeated)                  as repeated_headers,
           quantile_cont(vp_header_age_s, 0.95)                 as header_age_p95_s
    from {{ ref('stg_snapshots') }}
),
cov as (select sum(seconds) / 3600.0 as observed_hours, count(*) as windows from {{ ref('int_observation_windows') }})
select raw.raw_rows, pos.*, 1 - pos.reports / raw.raw_rows as duplicate_share,
       pos.out_of_order / pos.reports as out_of_order_share, snap.*, cov.*
from raw, pos, snap, cov
