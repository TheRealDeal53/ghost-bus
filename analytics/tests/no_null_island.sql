-- (0,0) "null island" fixes are dropped in staging
select vehicle from {{ ref('stg_positions') }} where lat = 0 and lon = 0
