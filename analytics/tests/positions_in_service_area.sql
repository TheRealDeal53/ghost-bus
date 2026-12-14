-- King County bounding box (generous); reports outside it are bad fixes
select vehicle, vehicle_ts from {{ ref('stg_positions') }}
where lat not between 46.9 and 48.3 or lon not between -122.6 and -121.0
