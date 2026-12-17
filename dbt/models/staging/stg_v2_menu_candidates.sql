{{ config(
    materialized='view',
    enabled=(target.name == 'v2_dev' or var('enable_v2_models', false))
) }}

-- Independent of any single runtime snapshot; downstream incremental models
-- and snapshot-scoped tests filter explicitly by var('snapshot_id', none).
select
    c.candidate_row_id,
    c.snapshot_id,
    c.raw_run_id,
    c.source_id,
    c.restaurant_id,
    c.provider,
    c.provider_store_id,
    c.source_item_id,
    c.menu_item_id,
    nullif(trim(c.observed_name), '') as observed_name,
    nullif(trim(c.normalized_name), '') as normalized_name,
    c.price_cents,
    c.currency,
    c.price_kind,
    nullif(trim(c.options_metadata), '') as options_metadata,
    nullif(trim(c.category), '') as category,
    c.fulfillment_mode,
    c.observed_at,
    c.staged_at,
    s.status as snapshot_status
from {{ source('crumbs_v2', 'menu_price_candidates') }} c
join {{ source('crumbs_v2', 'menu_snapshots') }} s
  on s.snapshot_id = c.snapshot_id
left join {{ source('crumbs_v2', 'snapshot_expiry_ledger') }} e
  on e.snapshot_id = c.snapshot_id
where e.snapshot_id is null
  and c.snapshot_id is not null
  and c.menu_item_id is not null
  and c.price_cents >= 0
  and c.currency = 'USD'
  and c.price_kind in ('displayed', 'starting_price')
