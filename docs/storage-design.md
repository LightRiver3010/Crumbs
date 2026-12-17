# Crumbs v2 Storage and Data Modeling Design Contract

Status: Stage 1 contract and isolation specification (targeting development dataset `crumbs_v2_dev`; existing `raw`, `receipts`, and `analytics` datasets remain untouched).
Authoritative plan: [Crumbs_Storage_and_Data_Modeling_Plan.pdf](../Crumbs_Storage_and_Data_Modeling_Plan.pdf).

---

## 1. Core Architectural Decisions

- **No `dim_menu_sources` table:** `provider` sits directly on `dim_menu_items` and `menu_snapshots`; `source_id` stays an operational registry key in `config/sources.json`, and `menu_snapshots` freezes capture-time `source_url` and delivery context.
- **Whole-snapshot current menu:** `current_menus` holds one approved `snapshot_id` pointer per `source_id` (no age cutoff; always displays scrape timestamp). Removed items disappear from `current_menus` without erasing historical rows in `fact_menu_prices`.
- **Scrape completeness boundary:** Saving candidate rows is not approval. Every detected menu listing must parse with a valid nonnegative integer displayed/base price (`starting_price` allowed with an options-excluded qualification; customization-only add-on records ignored). Any detected menu listing missing a usable price fails snapshot approval. Full-menu capture in the fetched response remains a documented assumption, not a scraper proof.
- **Purchases independent of menus:** Confirmed receipt items are saved in `fact_order_items` without requiring a foreign key to `dim_menu_items`. Matching runs at comparison time by `restaurant_id` + normalized item name inside the selected historical snapshots.
- **Single normal writer per table:**
  - **Python / parameterized SQL:** `dim_restaurants`, `menu_snapshots`, `menu_price_candidates`, `current_menus`, `ingestion_attempts`, `snapshot_expiry_ledger`, `raw_deletion_queue`, `upload_extractions`, `fact_orders`, `fact_order_items`, `upload_orders`, `comparison_results`, and retention deletes.
  - **dbt:** standardized candidate views, `dim_menu_items`, `fact_menu_prices`, `mart_current_menu`, and snapshot-scoped validation tests.

---

## 2. Table Grains, Keys, and Relationships

BigQuery does not enforce primary or foreign keys; uniqueness and referential integrity are validated in Python and dbt tests.

### Menu & Catalog Tables

| Table | Grain (1 row = ...) | Primary / Unique Key | Key Columns & Relationships |
|---|---|---|---|
| `dim_restaurants` | One physical restaurant branch | `restaurant_id` | `restaurant_id`, `display_name`, optional `address` / `location_label`, `updated_at` |
| `dim_menu_items` | One provider listing within a configured source | `menu_item_id = sha256(source_id \| provider \| source_item_id)` | `menu_item_id`, `restaurant_id`, `provider`, `source_id`, `provider_store_id`, `source_item_id`, `fulfillment_mode`, `current_display_name`, `first_seen_at`, `last_seen_at`. Never hash name or price. |
| `menu_snapshots` | One processed version of one raw scrape | `snapshot_id = sha256(raw_run_id \| parser_version \| transform_version)` | `snapshot_id`, `raw_run_id`, `source_id`, `restaurant_id`, `provider`, `provider_store_id`, `fulfillment_mode`, `currency`, `source_url`, `source_context`, `observed_at` (UTC), `parser_version`, `transform_version`, `status`, row/error counts, `raw_uri`, `validation_report` |
| `fact_menu_prices` | One listing observed in one snapshot | `observation_id = sha256(snapshot_id \| menu_item_id)`; unique `(snapshot_id, menu_item_id)` | `observation_id`, `snapshot_id`, `menu_item_id`, `observed_name`, `normalized_name`, `price_cents`, `currency`, `price_kind`, `options_metadata`, `category`, `observed_at` |
| `current_menus` | One published live pointer per `source_id` | `source_id` | `source_id`, `snapshot_id`, `published_at` |

### Receipt & Comparison Tables

| Table | Grain (1 row = ...) | Primary / Unique Key | Key Columns & Relationships |
|---|---|---|---|
| `upload_extractions` | One uploaded receipt image within one session | `(session_id, upload_id)` | `session_id`, `upload_id`, `image_uri`, `uploaded_at`, `confirmed_at`, `image_deleted_at`, `image_delete_status`, `extraction_status`, `raw_extraction_payload` |
| `fact_orders` | One current confirmed order | `order_id` | `order_id`, `session_id`, nullable `restaurant_id`, `original_restaurant_text`, nullable `provider`, `provider_reference`, `order_date`, optional `order_at`, `date_precision`, `order_date_text`, `currency`, `total_cents`, `input_version`, `updated_at`. Order totals live once here only. |
| `fact_order_items` | One current line within one confirmed order | `line_id`; unique `(order_id, line_number)` | `line_id`, `order_id`, `line_number`, `original_name`, `normalized_name`, nullable `quantity`, nullable `receipt_amount_cents`, `amount_basis` (`unit`/`line`/`unknown`), optional `confirmed_unit_cents`, `confirmed_line_cents` |
| `upload_orders` | One upload-to-order link (M:N) | `(session_id, upload_id, order_id)` | Preserves deduplicated shared orders when multiple screenshots cover one order and avoids orphan deletes |
| `comparison_results` | Derived savings cache per order and version | `(order_id, input_version, calculation_version, source_generation)` | Selected provider `snapshot_id`s and `observed_at` dates, compared/excluded counts, actual compared spend, cheapest split basket, signed savings |

### Operational Support Tables

- `menu_price_candidates`: staged parsed items keyed by `(snapshot_id, menu_item_id)` prior to validation and dbt publication.
- `ingestion_attempts`: append-only attempt log (`attempt_id`, `raw_run_id`, `snapshot_id`, `source_id`, `stage`, `status`, `error_message`, `diagnostics_uri`) so failed retries never revoke an already-approved snapshot.
- `snapshot_expiry_ledger`: records pruned `snapshot_id`s and `raw_run_id`s so replay or dbt runs never silently resurrect expired history.
- `raw_deletion_queue`: tracks S3 raw object prefixes queued for retryable deletion only after warehouse pruning commits.

---

## 3. Normalization, Status Transitions, and Price Rules

### Item Name Normalization (`name_key`)
Matches `menu_comparison.restaurant.name_key`:
```python
re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name or "")).strip().casefold()
```
- **Preserves:** numbers, sizes (`"12 oz"`, `"2 pc"`), and punctuation.
- **Disallowed:** parenthetical stripping, size/quantity inference, fuzzy matching, or curated cross-provider equivalences.
- **Ambiguity rule:** Multiple rows sharing the same `normalized_name` within one provider snapshot make that name ambiguous and excluded from automated savings claims.

### Snapshot Status Transitions (`menu_snapshots.status`)
```text
  [staged] ──(validation + dbt tests pass)──▶ [approved] ──(newer revision replaces)──▶ [superseded]
     │
     └──(parse, completeness, or test failure)──▶ [failed]
```
- Only `approved` snapshots are visible to `current_menus` and historical receipt comparisons.
- Failed runs never mutate `current_menus` and never revoke an existing `approved` snapshot.
- `superseded` revisions are excluded from historical selection; older approved backfills can enter `approved` history without replacing a newer `current_menus` pointer.

### Price Basis & Receipt Amount Rules
- **Menu listings (`fact_menu_prices.price_kind`):**
  - `"displayed"`: exact standalone price displayed for the listing.
  - `"starting_price"`: base/starting-at price (e.g., `"$10+"`), stored with `"options_unverified"` in `options_metadata` (moved out of `variant`); carries a customization-excluded caveat in the UI.
  - Unpriced listings fail snapshot approval (`failed`).
- **Receipt lines (`fact_order_items.amount_basis`):**
  - `"unit"`: `receipt_amount_cents` is per single unit (`actual_line_cents = quantity * receipt_amount_cents`).
  - `"line"`: `receipt_amount_cents` is the total paid for that line (`actual_line_cents = receipt_amount_cents`).
  - `"unknown"`: printed amount meaning is unresolved; excluded from savings totals until confirmed by the user. Missing `quantity` remains `NULL` (never defaulted to `1`).

---

## 4. Historical Snapshot Selection & Savings Formula

### Independent Per-Provider Snapshot Selection
1. Require confirmed `restaurant_id`, `provider`, `order_date` (or `order_at`), known `quantity`, and interpretable line amount (`unit` or `line`). Unknowns block automated comparison for the missing piece and surface explicit user prompts.
2. Filter `menu_snapshots` to `status = 'approved'` matching `restaurant_id`, `provider`, `currency = 'USD'`, and ordering context (`DELIVERY` first; never mix pickup and delivery).
3. Rank candidates independently per provider (`ubereats` and `doordash`):
   - **Exact `order_at` timestamp (`date_precision = 'timestamp'`):** minimize `ABS(TIMESTAMP_DIFF(observed_at, order_at, SECOND))`.
   - **Date-only (`date_precision = 'date'`):** convert `observed_at` UTC -> `America/New_York` calendar date; prefer matching local calendar date (`day_gap = 0`), otherwise minimize `ABS(DATE_DIFF(observed_date_ny, order_date, DAY))`.
   - **Tie-breakers:** earlier date/time first, then latest approved capture within that calendar date, then deterministic `snapshot_id`.
   - **No maximum time gap:** future and multi-year gaps remain eligible and explicitly labeled (`"same-day observation"` vs. `"estimated from nearest retained snapshot"` with provider dates and signed gaps).

### Savings Definition
Across receipt lines uniquely matched by `normalized_name` on **both** selected provider snapshots:
```text
Savings = actual_paid_for_compared_items - SUM(quantity * MIN(ubereats_price_cents, doordash_price_cents))
```
- Signed integer cents: negative means the user paid less than the split-provider menu minimum.
- Excludes taxes, delivery/service fees, tips, and order-level promos.
- Partial coverage must explicitly state how many receipt lines were included vs. excluded and why.

---

## 5. Retention, Corrections, and Image Deletion

- **Retained snapshot set per `source_id`:** union of:
  1. The **2 newest `approved` captures** (by `observed_at`, even if older than 6 months; explicitly protects `current_menus.snapshot_id`).
  2. The **newest `approved` capture in each Monday-start `America/New_York` calendar week** within the last **6 calendar months**.
- **Cleanup execution:** runs daily after publication inside the same warehouse serialization lock; transactionally deletes unprotected `fact_menu_prices`, `menu_price_candidates`, and `menu_snapshots` headers together, writes `snapshot_expiry_ledger`, invalidates affected `comparison_results`, and queues unneeded S3 prefixes in `raw_deletion_queue` (only when no retained revision shares that `raw_run_id`). Failed-attempt diagnostics in `ingestion_attempts` default to **7 days**.
- **In-place receipt corrections:** preserve `order_id`, update `fact_orders` and replace its `fact_order_items` set in one BigQuery transaction, recompute `input_version`, check `provider_reference` collisions explicitly, and invalidate dependent `comparison_results`.
- **Receipt image deletion (S3):** configurable defaults of **3 days after `confirmed_at`** for confirmed uploads and **7 days after `uploaded_at`** for abandoned unconfirmed uploads, handling S3 object versions/noncurrent versions while leaving confirmed `fact_orders` and `fact_order_items` intact.

---

## 6. Hand-Filled Synthetic Example (Milestone 1)

Scenario: **Primo Too Amherst** (`primo-too-amherst`) has two delivery sources (`primo-too` on Uber Eats, `primo-too-doordash` on DoorDash) across two scrape dates (**Nov 18** and **Dec 8**), plus one confirmed **Nov 18** Uber Eats receipt uploaded by a student (`2` Burgers for `$24.00`, `1` Fries for `$5.00`, `$3.00` delivery fee = `$32.00` order total).

### `dim_restaurants`
| `restaurant_id` | `display_name` | `location_label` |
|---|---|---|
| `primo-too-amherst` | `Primo too Amherst` | `Amherst` |

### `dim_menu_items`
| `menu_item_id` | `restaurant_id` | `provider` | `source_id` | `source_item_id` | `current_display_name` |
|---|---|---|---|---|---|
| `mi_ue_burger` | `primo-too-amherst` | `ubereats` | `primo-too` | `ue-101` | `Burger` |
| `mi_ue_fries` | `primo-too-amherst` | `ubereats` | `primo-too` | `ue-102` | `Fries` |
| `mi_dd_burger` | `primo-too-amherst` | `doordash` | `primo-too-doordash` | `dd-201` | `Burger` |
| `mi_dd_fries` | `primo-too-amherst` | `doordash` | `primo-too-doordash` | `dd-202` | `Fries` |

### `menu_snapshots`
| `snapshot_id` | `source_id` | `restaurant_id` | `provider` | `observed_at` (UTC) | `status` |
|---|---|---|---|---|---|
| `snap_nov18_ue` | `primo-too` | `primo-too-amherst` | `ubereats` | `2026-11-18T17:00:00Z` | `approved` |
| `snap_nov18_dd` | `primo-too-doordash` | `primo-too-amherst` | `doordash` | `2026-11-18T17:05:00Z` | `approved` |
| `snap_dec08_ue` | `primo-too` | `primo-too-amherst` | `ubereats` | `2026-12-08T17:00:00Z` | `approved` |
| `snap_dec08_dd` | `primo-too-doordash` | `primo-too-amherst` | `doordash` | `2026-12-08T17:05:00Z` | `approved` |

### `current_menus`
| `source_id` | `snapshot_id` | `published_at` |
|---|---|---|
| `primo-too` | `snap_dec08_ue` | `2026-12-08T17:01:00Z` |
| `primo-too-doordash` | `snap_dec08_dd` | `2026-12-08T17:06:00Z` |

### `fact_menu_prices` (8 rows: 2 items × 2 providers × 2 snapshots)
| `observation_id` | `snapshot_id` | `menu_item_id` | `observed_name` | `normalized_name` | `price_cents` | `price_kind` |
|---|---|---|---|---|---|---|
| `obs_1` | `snap_nov18_ue` | `mi_ue_burger` | `Burger` | `burger` | `1000` | `displayed` |
| `obs_2` | `snap_nov18_ue` | `mi_ue_fries` | `Fries` | `fries` | `600` | `displayed` |
| `obs_3` | `snap_nov18_dd` | `mi_dd_burger` | `Burger` | `burger` | `1100` | `displayed` |
| `obs_4` | `snap_nov18_dd` | `mi_dd_fries` | `Fries` | `fries` | `400` | `displayed` |
| `obs_5` | `snap_dec08_ue` | `mi_ue_burger` | `Burger` | `burger` | `1200` | `displayed` |
| `obs_6` | `snap_dec08_ue` | `mi_ue_fries` | `Fries` | `fries` | `650` | `displayed` |
| `obs_7` | `snap_dec08_dd` | `mi_dd_burger` | `Burger` | `burger` | `1300` | `displayed` |
| `obs_8` | `snap_dec08_dd` | `mi_dd_fries` | `Fries` | `fries` | `450` | `displayed` |

### `upload_extractions`, `upload_orders`, `fact_orders`, `fact_order_items`
- `upload_extractions`: `(sess_1, upl_a, "s3://.../upl_a.jpg", confirmed_at="2026-11-18T18:10:00Z")`
- `upload_orders`: `(sess_1, upl_a, ord_1)`
- `fact_orders`: `(ord_1, sess_1, "primo-too-amherst", "Primo Too", "ubereats", "UE-9001", order_date=2026-11-18, date_precision="date", total_cents=3200)`
- `fact_order_items`:
  - `(line_1, ord_1, 1, "Burger", "burger", quantity=2, receipt_amount_cents=2400, amount_basis="line")`
  - `(line_2, ord_1, 2, "Fries", "fries", quantity=1, receipt_amount_cents=500, amount_basis="line")`

### Resulting Historical Comparison (`ord_1`)
- Selected snapshots: `snap_nov18_ue` and `snap_nov18_dd` (`"same-day observation"`, day gap `0` for both providers; `snap_dec08_*` ignored).
- Actual compared item spend: `2400 + 500 = 2900` cents (`$29.00`; `$3.00` delivery fee excluded).
- Cheapest split basket: `2 * min(1000, 1100) + 1 * min(600, 400) = 2000 + 400 = 2400` cents (`$24.00`).
- **Savings:** `2900 - 2400 = 500` cents (`$5.00`).
