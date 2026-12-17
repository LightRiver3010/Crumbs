# Project working decisions
- Use Amazon S3 for object storage, BigQuery for the warehouse, and ZenRows for initial menu fetching.
- Keep Airflow and dbt in the proposed stack.
- Google project: hackumass26. S3 bucket: student-delivery-raw-lightriver3010.
- Do not modify hackumass26plan or the original project blueprint without a user request.
- Never display .env contents, API keys, or cloud credentials.

# Storage and data modeling redesign plan (Dec 8, 2026)
- Authoritative specification PDF stored at `Crumbs_Storage_and_Data_Modeling_Plan.pdf` in the repository root.
- Preserve existing stack (S3, BigQuery, Airflow, dbt, Streamlit) and existing production tables during v2 validation; build first in an isolated development BigQuery dataset (e.g., `crumbs_v2_dev`) with deliberate dbt schema mapping.
- Out of scope: historical trend dashboard, new database, sophisticated item matching, price-change-only compression, and premature partitioning/clustering (defer storage optimization until after cutover measurements).

## Confirmed product decisions
- **Scrape approval**: Every detected menu listing must process and have a usable displayed/base price; a detected item without a usable price fails snapshot approval (do not treat no-price menu items as acceptable exclusions). Skip customization extraction; treat full-menu capture as a project assumption, not a proven guarantee.
- **Current menus**: Serve the latest approved snapshot per configured `source_id` with no age cutoff; always display when the data was scraped.
- **Item matching**: Same physical restaurant (`restaurant_id`) and same normalized item name (Unicode, case, and whitespace normalization only; preserve numbers, sizes, and punctuation; no size/quantity-in-name or customization equivalence). Multiple same-name listings in a provider snapshot are ambiguous. No canonical cross-provider item dimension is required.
- **Historical selection**: Independently per provider, choose the nearest retained approved snapshot to the order timestamp/date (no maximum time gap; future snapshots remain eligible and labeled). Label `"same-day observation"` (not proof of checkout-time pricing) vs. `"estimated from nearest retained snapshot"` with provider dates and gaps.
- **Savings definition**: `Savings = actual paid amount for compared items - sum(quantity * cheaper selected menu price)` across lines uniquely matched on both Uber Eats and DoorDash (keep signed result; exclude delivery charges, taxes, tips, and order-level promos; report partial coverage explicitly).
- **Corrections**: Replace incorrect confirmed order/item values in place (preserve `order_id`; no duplicate receipt versions) and invalidate/recompute dependent comparison results.
- **Retention**: Keep the union of the **latest 2 approved snapshots per source** plus **1 weekly approved snapshot** (Monday-start `America/New_York` weeks, latest capture per week) for up to **6 calendar months**, explicitly protecting `current_menus`. Preserve confirmed structured purchases; configurable defaults are **3 days post-confirmation** for receipt image deletion and **7 days** for abandoned unconfirmed images and failed-attempt diagnostics.

## Target tables, grains, and keys
- **No `dim_menu_sources` table**: put `provider` on `dim_menu_items`, keep `source_id` as an operational key in `config/sources.json`, and freeze `source_url`/context inside `menu_snapshots`.
- **`dim_restaurants`** (1 physical restaurant branch): `restaurant_id` (key), `display_name`, optional address/location; verify paired providers refer to the same branch.
- **`dim_menu_items`** (1 provider listing within a configured source): `menu_item_id` (key = `hash(source_id, provider, source_item_id)` — never hash price or name), `restaurant_id`, `provider`, `source_id`, `provider_store_id`, `source_item_id`, `fulfillment_mode`, `current_display_name`.
- **`menu_snapshots`** (1 processed version of 1 raw scrape): `snapshot_id` (key = deterministic from `raw_run_id` + parser/transform versions), `raw_run_id`, `source_id`, `restaurant_id`, `provider`, `provider_store_id`, `fulfillment_mode`, `currency`, `source_url`/context, `observed_at` (UTC), `parser_version`, `transform_version`, `status`, row/error counts, `raw_uri`, validation report.
- **`fact_menu_prices`** (1 listing observed in 1 snapshot): `observation_id` (key), `snapshot_id`, `menu_item_id`, `observed_name`, `normalized_name`, `price_cents`, `currency`, `price_kind`, optional `category`; unique `(snapshot_id, menu_item_id)`. Move `"starting_price; options_unverified"` out of `variant` into `price_kind`/options metadata.
- **`current_menus`** (1 published pointer per `source_id`): `source_id` (key), `snapshot_id`, `published_at`. Whole-snapshot reference replaces per-item latest selection.
- **`upload_extractions`** (1 upload within 1 session): `Key(session_id, upload_id)`, `image_uri`, `uploaded_at`, `confirmed_at`, `image_deleted_at`, extraction status (keep separate from corrected purchase facts).
- **`fact_orders`** (1 current confirmed order): `order_id` (key), `session_id`, `restaurant_id` (nullable), `original_restaurant_text`, `provider` (nullable), `provider_reference`, `order_date`, optional `order_at`, `date_precision`, `order_date_text`, `currency`, `total_cents`, `input_version` (hash of current confirmed values), `updated_at`. Store order totals once here only; never sum totals after a 1-to-many join to items.
- **`fact_order_items`** (1 current line within an order): `line_id` (key), `order_id`, `line_number`, `original_name`, `normalized_name`, `quantity`, `receipt_amount_cents`, `amount_basis` (`unit`/`line`/`unknown`), optional confirmed unit/line amounts (missing quantities/amounts stay `NULL`).
- **`upload_orders`** (1 upload-to-order link): `Key(session_id, upload_id, order_id)`. Multiple uploads can reference one deduplicated order; removing one link must not delete a still-referenced order.
- **`comparison_results`** (optional derived cache, 1 result per order & calculation version): `input_version`, `calculation_version`, selected snapshot IDs/dates, compared-line count, excluded reasons, monetary inputs/results. Invalidate on receipt/rule edits, nearer new snapshots, or pruning.
- **Operational support objects**: parsed-candidate staging table, separate ingestion-attempt log (failed retries must not revoke an approved snapshot), and an expiry ledger (so replay/dbt cannot resurrect pruned data). Single normal writer per table (Python/SQL for config, snapshots, candidates, pointers, receipts, retention; dbt for candidate views, `dim_menu_items`, `fact_menu_prices`, `mart_current_menu`, tests). BigQuery does not enforce PK/FK constraints; validate uniqueness and relationships in code/tests.

## Core pipeline, selection, and lifecycle rules
- **Ingestion & publication**: Keep immutable HTML/manifests in S3; replay reuses original `observed_at`. Saving candidate rows is not approval. Require store/source match, `>= 1` listing, supported currency, integer nonnegative prices, no unresolved parse errors, no conflicting duplicate item IDs, and matching staged/final counts. Mark replaced processing revisions superseded so history excludes them.
- **Airflow concurrency**: Replace shared `all_sources_success` gate with independent per-source `ingest -> build/test -> publish` chains passing raw-run and snapshot IDs. Serialize dbt/shared warehouse mutation (and manual CLI replays) through a 1-slot pool/lock with distinct per-invocation target and log dirs. Run retention after publications settle; cleanup failure must never revoke an approved snapshot.
- **Historical selection & receipt safeguards**: Never infer provider from price parity, strip parentheticals, first-substring match restaurants, silently substitute today's date, or default missing quantities to 1; leave unknowns unresolved for user correction. Filter approved retained snapshots by restaurant, provider, currency, and ordering context (`DELIVERY` first, no mixing pickup/delivery). Rank by min `|observed_at - order_at|` for exact timestamps, or same `America/New_York` calendar date / min calendar-day distance for date-only orders; tie-break by earlier date/time, latest approved capture within one date, then stable ID.
- **Atomic corrections & retention**: Save uploads, associations, orders, and item lines atomically; check changed `provider_reference` for collisions explicitly. On retention cleanup, compute protected set consistently, delete unprotected price rows/candidates/headers together, record expiry ledger, and queue unneeded S3 raw objects for retryable deletion (protecting raw runs shared across retained revisions). Receipt image deletion must be confirmation-aware (not naive upload-age expiry) and handle S3 versions/noncurrent versions.

## Implementation stages (1–9) & execution gates
1. **Contracts & isolation**: Add `docs/storage-design.md` and v2 SQL under `sql/`; centralize project/dataset config (`shared/settings.py`, dbt configs) into one dev dataset and fix dbt custom schema suffixes.
2. **Ingestion & candidate storage**: Separate capture, staging, validation (`menu_ingestion/validation.py`), and publication (`publication.py`); parameterize `merge_rows` destinations; fail snapshots on unpriced listings; separate `starting_price` metadata from variants; capture category.
3. **dbt facts & current menu**: Add incremental `dim_menu_items.sql`, `fact_menu_prices.sql`, `mart_current_menu.sql`, and snapshot-scoped tests without filtering global views to one candidate.
4. **Independent Airflow chains**: Per-source publication chains in `airflow/dags/menu_ingestion.py`, cleanup DAG, and full packaging in `airflow/composer/stage.ps1`.
5. **Separate readers**: Route `get_catalog()` through `mart_current_menu`; add batched `menu_comparison/history.py`; switch to unique normalized-name matching; invalidate old caches.
6. **Receipts & safe corrections**: Update schemas/extraction/SQL/UI for `amount_basis`, timestamp/date precision, atomic edits preserving `order_id`, and `read_orders()` compatibility.
7. **Historical actual-paid savings**: Add `menu_comparison/receipt_comparison.py`; replace current-price baseline in `optimal_savings()`; surface partial coverage, dates, gaps, and red flags honestly.
8. **Retention & image deletion**: Add `menu_ingestion/retention.py` + preview/prune SQL and confirmation-aware S3 receipt image expiry.
9. **Migrate, reconcile, switch**: Backfill one 2-provider restaurant from S3 into dev under new completeness rules, pass the 12 acceptance cases and warehouse integration tests, migrate remaining sources, pause receipt writes briefly for reconciliation, cut over reads/writes together, and keep old tables read-only during verification.

# Communication & Learning Style
- **Default vs. interactive mode**: Explain directly by default; activate the full 4-step tutoring loop from `learning-mode` (`~/.agents/skills/learning-mode/SKILL.md` — recall-first diagnosis, concept-first teaching, say-it-back correction, 2–3 point recap) when the user explicitly asks to be tutored, guided by how they learn best, or quizzed.
- **Clarity & scaling**: Open with the core intuition and *why* before definitions, use real technical terms explained simply, keep paragraphs short (2–3 sentences, one idea each), and scale depth to the question.
- **ASCII diagrams & traps**: Draw compact fenced ASCII diagrams (~60 chars wide, ~15 lines max, framed in 1–2 sentences) whenever structure, state changes, keys, or flows matter; highlight invariants and common mistakes with `✗` / `✓` pairs and pair everyday analogies with concrete Crumbs/DE examples when doing substantial explanations.
- **Tone**: Warm, plain-spoken, direct, and willing to push back on flawed designs; skip emojis, cheerleading, and hollow praise (`"Great question!"`), and flag uncertainty instead of guessing.



