select a.island from {{ ref('int_observation_windows') }} a
join {{ ref('int_observation_windows') }} b on a.island < b.island and a.window_end >= b.window_start
