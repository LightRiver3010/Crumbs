# Crumbs v2 Cutover & Verification Runbook

Stage 9 cutover procedure aligned with [Crumbs_Storage_and_Data_Modeling_Plan.pdf](../Crumbs_Storage_and_Data_Modeling_Plan.pdf).

## 1. Pre-Cutover Validation (Isolated Dataset `crumbs_v2_dev`)
1. Backfill one two-provider restaurant (`primo-too` and `primo-too-doordash`) from immutable S3 snapshots without new ZenRows fetches:
   ```powershell
   python -m menu_ingestion.migrate_v2 --clear-synthetic --backfill-sources primo-too primo-too-doordash --reconcile
   ```
2. Verify all unit, regression, warehouse integration, and 12 acceptance tests pass:
   ```powershell
   python -m unittest discover -s tests -t . -v
   ```
3. Compile dbt models and inspect destination dataset mapping (`dbt compile --target v2_dev`) before deploying Composer updates via [stage.ps1](../airflow/composer/stage.ps1).

## 2. Full Backfill & Coordinated Switch
1. Backfill all remaining enabled sources in `config/sources.json` from S3 into the target v2 dataset (`crumbs_v2_prod` or `--dataset crumbs_v2_dev`):
   ```powershell
   python -m menu_ingestion.migrate_v2 --backfill-sources --reconcile
   ```
2. **Pause live receipt writes briefly** (maintenance banner / read-only guard on Streamlit upload confirmation) so v1 counts freeze cleanly during final migration.
3. Migrate all v1 receipts (`receipts.upload_extractions` and `receipts.user_orders`) preserving `order_id` and setting unknown item price meanings (`amount_basis = 'unknown'`) and missing quantities (`NULL`) explicitly:
   ```powershell
   python -m menu_ingestion.migrate_v2 --migrate-receipts --reconcile
   ```
4. Confirm `reconcile_v1_to_v2()` reports `menus_healthy = true` and `receipts_reconciled = true` (`v1_orders == v2_orders`, `v1_usd_total_cents == v2_usd_total_cents`, `v1_items == v2_items`, `orphan_v2_orders == 0`).
5. **Switch reads and writes together**:
   - Set `CRUMBS_BACKEND_VERSION=v2` and target `CRUMBS_V2_DATASET` atomically in deployment config (Streamlit + Composer Airflow Variables).
   - Clear cached Streamlit menus (`load_catalog.clear()`, `load_menus.clear()`); backend-scoped cache keys also auto-invalidate pre-cutover caches.
   - Resume receipt writes and verify landing browsing, historical receipt savings, and in-place saved-order corrections live.

## 3. Post-Cutover Retention & Rollback Guardrails
- Keep legacy datasets (`raw`, `receipts`, `analytics`) **read-only** through the initial verification window rather than dropping or overwriting them.
- Only enable the `delivery_menu_retention_cleanup` Airflow DAG after reviewing `python -m menu_ingestion.retention --dry-run` against the target dataset.
- **Rollback rule**: If rollback becomes necessary *after* new v2 receipt confirmations or in-place edits occurred, export and reconcile post-cutover v2 changes before restoring `CRUMBS_BACKEND_VERSION=v1`; never flip old readers back blindly over diverging receipt state.
