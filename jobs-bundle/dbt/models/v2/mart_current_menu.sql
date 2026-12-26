{{ config(
    materialized='view',
    enabled=(target.name == 'v2_dev' or var('enable_v2_models', false))
) }}

-- Whole-snapshot current menu view: replaces per-item latest selection so
-- removed items disappear immediately upon publishing a newer approved snapshot.
select
    cm.source_id,
    cm.snapshot_id,
    cm.published_at,
    s.raw_run_id,
    s.restaurant_id,
    r.display_name as restaurant_display_name,
    s.provider,
    s.provider_store_id,
    s.fulfillment_mode,
    s.observed_at,
    s.source_url,
    s.status as snapshot_status,
    p.observation_id,
    p.menu_item_id,
    mi.source_item_id,
    p.observed_name,
    p.normalized_name,
    p.price_cents,
    p.currency,
    p.price_kind,
    p.options_metadata,
    p.category
from {{ source('crumbs_v2', 'current_menus') }} cm
join {{ source('crumbs_v2', 'menu_snapshots') }} s
  on s.snapshot_id = cm.snapshot_id
join {{ ref('fact_menu_prices') }} p
  on p.snapshot_id = s.snapshot_id
join {{ ref('dim_menu_items') }} mi
  on mi.menu_item_id = p.menu_item_id
left join {{ source('crumbs_v2', 'dim_restaurants') }} r
  on r.restaurant_id = s.restaurant_id
left join {{ source('crumbs_v2', 'snapshot_expiry_ledger') }} e
  on e.snapshot_id = s.snapshot_id
where s.status = 'approved'
  and e.snapshot_id is null
