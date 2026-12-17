{{ config(
    materialized='incremental',
    unique_key='observation_id',
    incremental_strategy='merge',
    enabled=(target.name == 'v2_dev' or var('enable_v2_models', false))
) }}

{% set snap = var('snapshot_id', none) %}
{% if snap is not none and ("'" in snap or ";" in snap or " " in snap or "`" in snap) %}
  {{ exceptions.raise_compiler_error("Invalid snapshot_id variable.") }}
{% endif %}
{% if execute and not is_incremental() and snap is not none %}
  {{ exceptions.raise_compiler_error("Refusing full-refresh of fact_menu_prices from a single snapshot_id.") }}
{% endif %}

select
    candidate_row_id as observation_id,
    snapshot_id,
    menu_item_id,
    observed_name,
    normalized_name,
    price_cents,
    currency,
    price_kind,
    options_metadata,
    category,
    observed_at
from {{ ref('stg_v2_menu_candidates') }}
where snapshot_status in ('staged', 'approved')
{% if is_incremental() and snap is not none %}
  and snapshot_id = '{{ snap }}'
{% endif %}
