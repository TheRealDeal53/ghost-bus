select *
from {{ lake('trip_updates') }}
where start_date is not null and trip_id is not null
