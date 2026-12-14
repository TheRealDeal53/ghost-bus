-- Scheduled first departure and last arrival of each trip, in seconds of the service day.
select
    trip_id,
    min({{ hms_to_s('departure_time') }}) as start_s,
    max({{ hms_to_s('arrival_time') }})   as end_s,
    count(*)                              as n_stops
from {{ static('stop_times') }}
where arrival_time is not null and departure_time is not null
group by trip_id
