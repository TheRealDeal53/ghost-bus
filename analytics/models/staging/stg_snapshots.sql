-- One row per poll. Feed health lives here: how old the feed's own header was when we
-- received it, whether the feed repeated a header (no new data), and gaps in our polling.
select
    receipt_ts,
    vp_header_ts,
    tu_header_ts,
    n_vehicles,
    n_trip_updates,
    receipt_ts - vp_header_ts                                       as vp_header_age_s,
    receipt_ts - lag(receipt_ts) over (order by receipt_ts)          as poll_gap_s,
    receipt_ts - vp_header_ts > {{ var('stale_feed_s') }}           as vp_stale,
    coalesce(vp_header_ts = lag(vp_header_ts) over (order by receipt_ts), false) as vp_repeated
from {{ lake('snapshots') }}
