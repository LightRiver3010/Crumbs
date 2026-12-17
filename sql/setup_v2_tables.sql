-- Parameterized BigQuery DDL for Crumbs v2 isolated development/warehouse tables.
-- Format placeholders ({project}, {dataset}, {location}) must be validated identifiers only.

CREATE SCHEMA IF NOT EXISTS `{project}.{dataset}`
OPTIONS(location='{location}');

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.dim_restaurants` (
  restaurant_id STRING NOT NULL,
  display_name STRING NOT NULL,
  address STRING,
  location_label STRING,
  updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.dim_menu_items` (
  menu_item_id STRING NOT NULL,
  restaurant_id STRING NOT NULL,
  provider STRING NOT NULL,
  source_id STRING NOT NULL,
  provider_store_id STRING NOT NULL,
  source_item_id STRING NOT NULL,
  fulfillment_mode STRING NOT NULL,
  current_display_name STRING,
  first_seen_at TIMESTAMP NOT NULL,
  last_seen_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.menu_snapshots` (
  snapshot_id STRING NOT NULL,
  raw_run_id STRING NOT NULL,
  source_id STRING NOT NULL,
  restaurant_id STRING NOT NULL,
  provider STRING NOT NULL,
  provider_store_id STRING NOT NULL,
  fulfillment_mode STRING NOT NULL,
  currency STRING NOT NULL,
  source_url STRING NOT NULL,
  source_context STRING,
  observed_at TIMESTAMP NOT NULL,
  parser_version STRING NOT NULL,
  transform_version STRING NOT NULL,
  status STRING NOT NULL,
  detected_count INT64,
  deduplicated_count INT64,
  excluded_option_count INT64,
  failed_listing_count INT64,
  staged_count INT64,
  final_count INT64,
  raw_uri STRING NOT NULL,
  validation_report STRING,
  created_at TIMESTAMP NOT NULL,
  approved_at TIMESTAMP,
  superseded_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.menu_price_candidates` (
  candidate_row_id STRING NOT NULL,
  snapshot_id STRING NOT NULL,
  raw_run_id STRING NOT NULL,
  source_id STRING NOT NULL,
  restaurant_id STRING NOT NULL,
  provider STRING NOT NULL,
  provider_store_id STRING NOT NULL,
  source_item_id STRING NOT NULL,
  menu_item_id STRING NOT NULL,
  observed_name STRING NOT NULL,
  normalized_name STRING NOT NULL,
  price_cents INT64 NOT NULL,
  currency STRING NOT NULL,
  price_kind STRING NOT NULL,
  options_metadata STRING,
  category STRING,
  fulfillment_mode STRING NOT NULL,
  observed_at TIMESTAMP NOT NULL,
  staged_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.fact_menu_prices` (
  observation_id STRING NOT NULL,
  snapshot_id STRING NOT NULL,
  menu_item_id STRING NOT NULL,
  observed_name STRING NOT NULL,
  normalized_name STRING NOT NULL,
  price_cents INT64 NOT NULL,
  currency STRING NOT NULL,
  price_kind STRING NOT NULL,
  options_metadata STRING,
  category STRING,
  observed_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.current_menus` (
  source_id STRING NOT NULL,
  snapshot_id STRING NOT NULL,
  published_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.ingestion_attempts` (
  attempt_id STRING NOT NULL,
  raw_run_id STRING NOT NULL,
  snapshot_id STRING,
  source_id STRING NOT NULL,
  stage STRING NOT NULL,
  status STRING NOT NULL,
  error_message STRING,
  diagnostics_uri STRING,
  attempted_at TIMESTAMP NOT NULL,
  finished_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.snapshot_expiry_ledger` (
  snapshot_id STRING NOT NULL,
  raw_run_id STRING NOT NULL,
  source_id STRING NOT NULL,
  observed_at TIMESTAMP NOT NULL,
  reason STRING NOT NULL,
  expired_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.raw_deletion_queue` (
  queue_id STRING NOT NULL,
  raw_run_id STRING NOT NULL,
  source_id STRING NOT NULL,
  s3_prefix STRING NOT NULL,
  raw_uri STRING,
  status STRING NOT NULL,
  attempt_count INT64 NOT NULL,
  last_error STRING,
  queued_at TIMESTAMP NOT NULL,
  deleted_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.upload_extractions` (
  session_id STRING NOT NULL,
  upload_id STRING NOT NULL,
  image_uri STRING,
  uploaded_at TIMESTAMP NOT NULL,
  confirmed_at TIMESTAMP,
  image_deleted_at TIMESTAMP,
  image_delete_status STRING,
  extraction_status STRING NOT NULL,
  raw_extraction_payload STRING
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.fact_orders` (
  order_id STRING NOT NULL,
  session_id STRING NOT NULL,
  restaurant_id STRING,
  original_restaurant_text STRING,
  provider STRING,
  provider_reference STRING,
  order_date DATE,
  order_at TIMESTAMP,
  date_precision STRING,
  order_date_text STRING,
  currency STRING,
  total_cents INT64,
  input_version STRING NOT NULL,
  updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.fact_order_items` (
  line_id STRING NOT NULL,
  order_id STRING NOT NULL,
  line_number INT64 NOT NULL,
  original_name STRING NOT NULL,
  normalized_name STRING NOT NULL,
  quantity INT64,
  receipt_amount_cents INT64,
  amount_basis STRING NOT NULL,
  confirmed_unit_cents INT64,
  confirmed_line_cents INT64
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.upload_orders` (
  session_id STRING NOT NULL,
  upload_id STRING NOT NULL,
  order_id STRING NOT NULL,
  linked_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS `{project}.{dataset}.comparison_results` (
  order_id STRING NOT NULL,
  input_version STRING NOT NULL,
  calculation_version STRING NOT NULL,
  ubereats_snapshot_id STRING,
  ubereats_observed_at TIMESTAMP,
  doordash_snapshot_id STRING,
  doordash_observed_at TIMESTAMP,
  source_generation STRING NOT NULL,
  comparable_line_count INT64 NOT NULL,
  excluded_reasons_json STRING,
  actual_compared_cents INT64,
  cheapest_split_cents INT64,
  savings_cents INT64,
  details_json STRING,
  computed_at TIMESTAMP NOT NULL
);
