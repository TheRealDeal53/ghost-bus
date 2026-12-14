select service_date from {{ ref('fct_daily_ghosts') }} where ghost_rate < 0 or ghost_rate > 1 or ghosts > observable_trips
