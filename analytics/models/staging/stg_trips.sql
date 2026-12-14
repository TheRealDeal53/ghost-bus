select t.trip_id, t.route_id, t.service_id, t.direction_id, t.shape_id, t.trip_headsign,
       coalesce(cast(r.route_short_name as varchar), cast(r.route_long_name as varchar), t.route_id) as route_name
from {{ static('trips') }} t
left join {{ static('routes') }} r using (route_id)
