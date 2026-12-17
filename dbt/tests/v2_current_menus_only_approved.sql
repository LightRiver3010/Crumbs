{{ config(enabled=(target.name == 'v2_dev' or var('enable_v2_models', false))) }}

with fact_counts as (
    select snapshot_id, count(*) as row_count
    from {{ ref('fact_menu_prices') }}
    group by snapshot_id
)
select
    cm.source_id,
    cm.snapshot_id,
    s.status,
    coalesce(fc.row_count, 0) as fact_row_count
from {{ source('crumbs_v2', 'current_menus') }} cm
left join {{ source('crumbs_v2', 'menu_snapshots') }} s
  on s.snapshot_id = cm.snapshot_id
left join {{ source('crumbs_v2', 'snapshot_expiry_ledger') }} e
  on e.snapshot_id = cm.snapshot_id
left join fact_counts fc
  on fc.snapshot_id = cm.snapshot_id
where s.snapshot_id is null
   or s.source_id != cm.source_id
   or s.status != 'approved'
   or e.snapshot_id is not null
   or coalesce(fc.row_count, 0) < 1
