{{ config(enabled=(target.name == 'v2_dev' or var('enable_v2_models', false))) }}

{% set snap = var('snapshot_id', none) %}
{% if snap is not none and ("'" in snap or ";" in snap or " " in snap or "`" in snap) %}
  {{ exceptions.raise_compiler_error("Invalid snapshot_id variable.") }}
{% endif %}

with scoped as (
    select *
    from {{ ref('fact_menu_prices') }}
    {% if snap is not none %}
    where snapshot_id = '{{ snap }}'
    {% endif %}
),
bad_rows as (
    select observation_id, snapshot_id, 'invalid_fields' as failure_reason
    from scoped
    where observation_id is null
       or snapshot_id is null
       or menu_item_id is null
       or observed_name is null
       or normalized_name is null
       or price_cents is null
       or price_cents < 0
       or currency != 'USD'
       or price_kind not in ('displayed', 'starting_price')
),
duplicate_items as (
    select any_value(observation_id) as observation_id, snapshot_id, 'duplicate_menu_item' as failure_reason
    from scoped
    group by snapshot_id, menu_item_id
    having count(*) > 1
)
select * from bad_rows
union all
select * from duplicate_items
