{{ config(
    materialized='incremental',
    unique_key='menu_item_id',
    incremental_strategy='merge',
    enabled=(target.name == 'v2_dev' or var('enable_v2_models', false))
) }}

{% set snap = var('snapshot_id', none) %}
{% if snap is not none and ("'" in snap or ";" in snap or " " in snap or "`" in snap) %}
  {{ exceptions.raise_compiler_error("Invalid snapshot_id variable.") }}
{% endif %}
{% if execute and not is_incremental() and snap is not none %}
  {{ exceptions.raise_compiler_error("Refusing full-refresh of dim_menu_items from a single snapshot_id.") }}
{% endif %}

with scoped as (
    select *
    from {{ ref('stg_v2_menu_candidates') }}
    where snapshot_status in ('staged', 'approved')
    {% if is_incremental() and snap is not none %}
      and snapshot_id = '{{ snap }}'
    {% endif %}
),
latest_per_item as (
    select
        menu_item_id,
        restaurant_id,
        provider,
        source_id,
        provider_store_id,
        source_item_id,
        fulfillment_mode,
        observed_name,
        observed_at,
        min(observed_at) over (partition by menu_item_id) as batch_first_seen_at,
        max(observed_at) over (partition by menu_item_id) as batch_last_seen_at
    from scoped
    qualify row_number() over (
        partition by menu_item_id
        order by observed_at desc, staged_at desc, snapshot_id desc
    ) = 1
)
select
    l.menu_item_id,
    l.restaurant_id,
    l.provider,
    l.source_id,
    l.provider_store_id,
    l.source_item_id,
    l.fulfillment_mode,
    {% if is_incremental() %}
    case
        when existing.last_seen_at is not null and l.observed_at < existing.last_seen_at
        then existing.current_display_name
        else l.observed_name
    end as current_display_name,
    least(coalesce(existing.first_seen_at, l.batch_first_seen_at), l.batch_first_seen_at) as first_seen_at,
    greatest(coalesce(existing.last_seen_at, l.batch_last_seen_at), l.batch_last_seen_at) as last_seen_at
    {% else %}
    l.observed_name as current_display_name,
    l.batch_first_seen_at as first_seen_at,
    l.batch_last_seen_at as last_seen_at
    {% endif %}
from latest_per_item l
{% if is_incremental() %}
left join {{ this }} existing
  on existing.menu_item_id = l.menu_item_id
{% endif %}
