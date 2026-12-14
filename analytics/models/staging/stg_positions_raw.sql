-- Every vehicle position exactly as polled (the same report appears in several polls).
select *, receipt_ts - vehicle_ts as skew_s
from {{ lake('positions') }}
