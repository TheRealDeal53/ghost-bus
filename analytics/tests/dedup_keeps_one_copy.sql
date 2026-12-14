select vehicle, vehicle_ts from {{ ref('stg_positions') }} group by all having count(*) > 1
