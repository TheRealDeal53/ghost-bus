-- A ghost must have no vehicle report on that trip at all.
select o.trip_key from {{ ref('fct_trip_outcomes') }} o
join {{ ref('stg_positions') }} p on p.start_date = o.service_date and p.trip_id = o.trip_id
where o.outcome = 'ghost'
