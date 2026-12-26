{{ config(enabled=(target.name == 'v2_dev' or var('enable_v2_models', false))) }}

{% set snap = var('snapshot_id', none) %}
{% if snap is not none and ("'" in snap or ";" in snap or " " in snap or "`" in snap) %}
  {{ exceptions.raise_compiler_error("Invalid snapshot_id variable.") }}
{% endif %}

with target_snapshots as (
    select
        snapshot_id,
        staged_count
    from {{ source('crumbs_v2', 'menu_snapshots') }}
    where status in ('staged', 'approved')
    {% if snap is not none %}
      and snapshot_id = '{{ snap }}'
    {% endif %}
),
fact_counts as (
    select
        snapshot_id,
        count(*) as fact_count,
        count(distinct menu_item_id) as unique_item_count
    from {{ ref('fact_menu_prices') }}
    {% if snap is not none %}
    where snapshot_id = '{{ snap }}'
    {% endif %}
    group by snapshot_id
)
select
    s.snapshot_id,
    s.staged_count,
    coalesce(f.fact_count, 0) as fact_count,
    coalesce(f.unique_item_count, 0) as unique_item_count
from target_snapshots s
left join fact_counts f
  on f.snapshot_id = s.snapshot_id
where coalesce(f.fact_count, 0) < 1
   or coalesce(f.fact_count, 0) != coalesce(s.staged_count, -1)
   or coalesce(f.unique_item_count, 0) != coalesce(f.fact_count, -1)
