{% macro lake(table) -%}
read_parquet('{{ var("lake") }}/{{ table }}/*/*.parquet', hive_partitioning = true)
{%- endmacro %}

{% macro static(table) -%}
read_parquet('{{ var("lake") }}/static/{{ table }}.parquet')
{%- endmacro %}

{# GTFS times are seconds after "noon minus 12h" of the service day (DST-safe). #}
{% macro service_day_origin(yyyymmdd) -%}
(epoch(make_timestamptz(cast(substr({{ yyyymmdd }},1,4) as int), cast(substr({{ yyyymmdd }},5,2) as int),
                        cast(substr({{ yyyymmdd }},7,2) as int), 12, 0, 0, 'America/Los_Angeles')) - 43200)
{%- endmacro %}

{% macro hms_to_s(col) -%}
(cast(split_part({{ col }}, ':', 1) as int) * 3600 + cast(split_part({{ col }}, ':', 2) as int) * 60
 + cast(split_part({{ col }}, ':', 3) as int))
{%- endmacro %}
