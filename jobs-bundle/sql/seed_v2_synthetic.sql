-- Idempotent synthetic example seed (Milestone 1 / Stage 1) for isolated v2 development datasets.
-- Format placeholders ({project}, {dataset}) must be validated identifiers only.

BEGIN TRANSACTION;

MERGE `{project}.{dataset}.dim_restaurants` T
USING (
  SELECT 'primo-too-amherst' AS restaurant_id, 'Primo too Amherst' AS display_name,
         CAST(NULL AS STRING) AS address, 'Amherst' AS location_label,
         TIMESTAMP '2026-12-08T17:00:00Z' AS updated_at
) S
ON T.restaurant_id = S.restaurant_id
WHEN MATCHED THEN UPDATE SET
  display_name = S.display_name, location_label = S.location_label, updated_at = S.updated_at
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.dim_menu_items` T
USING (
  SELECT 'mi_ue_burger' AS menu_item_id, 'primo-too-amherst' AS restaurant_id, 'ubereats' AS provider,
         'primo-too' AS source_id, 'store_ue_primo' AS provider_store_id, 'ue-101' AS source_item_id,
         'DELIVERY' AS fulfillment_mode, 'Burger' AS current_display_name,
         TIMESTAMP '2026-11-18T17:00:00Z' AS first_seen_at, TIMESTAMP '2026-12-08T17:00:00Z' AS last_seen_at
  UNION ALL
  SELECT 'mi_ue_fries', 'primo-too-amherst', 'ubereats', 'primo-too', 'store_ue_primo', 'ue-102',
         'DELIVERY', 'Fries', TIMESTAMP '2026-11-18T17:00:00Z', TIMESTAMP '2026-12-08T17:00:00Z'
  UNION ALL
  SELECT 'mi_dd_burger', 'primo-too-amherst', 'doordash', 'primo-too-doordash', 'store_dd_primo', 'dd-201',
         'DELIVERY', 'Burger', TIMESTAMP '2026-11-18T17:05:00Z', TIMESTAMP '2026-12-08T17:05:00Z'
  UNION ALL
  SELECT 'mi_dd_fries', 'primo-too-amherst', 'doordash', 'primo-too-doordash', 'store_dd_primo', 'dd-202',
         'DELIVERY', 'Fries', TIMESTAMP '2026-11-18T17:05:00Z', TIMESTAMP '2026-12-08T17:05:00Z'
) S
ON T.menu_item_id = S.menu_item_id
WHEN MATCHED THEN UPDATE SET
  current_display_name = S.current_display_name, last_seen_at = S.last_seen_at
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.menu_snapshots` T
USING (
  SELECT 'snap_nov18_ue' AS snapshot_id, 'raw_nov18_ue' AS raw_run_id, 'primo-too' AS source_id,
         'primo-too-amherst' AS restaurant_id, 'ubereats' AS provider, 'store_ue_primo' AS provider_store_id,
         'DELIVERY' AS fulfillment_mode, 'USD' AS currency, 'https://example.invalid/primo-ue' AS source_url,
         'DELIVERY|USD' AS source_context, TIMESTAMP '2026-11-18T17:00:00Z' AS observed_at,
         'ubereats-v2' AS parser_version, 'v2' AS transform_version, 'approved' AS status,
         2 AS detected_count, 2 AS deduplicated_count, 0 AS excluded_option_count,
         0 AS failed_listing_count, 2 AS staged_count, 2 AS final_count,
         's3://synthetic/raw/nov18/ue/response.html' AS raw_uri, '{}' AS validation_report,
         TIMESTAMP '2026-11-18T17:00:30Z' AS created_at, TIMESTAMP '2026-11-18T17:01:00Z' AS approved_at,
         CAST(NULL AS TIMESTAMP) AS superseded_at
  UNION ALL
  SELECT 'snap_nov18_dd', 'raw_nov18_dd', 'primo-too-doordash', 'primo-too-amherst', 'doordash', 'store_dd_primo',
         'DELIVERY', 'USD', 'https://example.invalid/primo-dd', 'DELIVERY|USD',
         TIMESTAMP '2026-11-18T17:05:00Z', 'doordash-v2', 'v2', 'approved',
         2, 2, 0, 0, 2, 2, 's3://synthetic/raw/nov18/dd/response.html', '{}',
         TIMESTAMP '2026-11-18T17:05:30Z', TIMESTAMP '2026-11-18T17:06:00Z', CAST(NULL AS TIMESTAMP)
  UNION ALL
  SELECT 'snap_dec08_ue', 'raw_dec08_ue', 'primo-too', 'primo-too-amherst', 'ubereats', 'store_ue_primo',
         'DELIVERY', 'USD', 'https://example.invalid/primo-ue', 'DELIVERY|USD',
         TIMESTAMP '2026-12-08T17:00:00Z', 'ubereats-v2', 'v2', 'approved',
         2, 2, 0, 0, 2, 2, 's3://synthetic/raw/dec08/ue/response.html', '{}',
         TIMESTAMP '2026-12-08T17:00:30Z', TIMESTAMP '2026-12-08T17:01:00Z', CAST(NULL AS TIMESTAMP)
  UNION ALL
  SELECT 'snap_dec08_dd', 'raw_dec08_dd', 'primo-too-doordash', 'primo-too-amherst', 'doordash', 'store_dd_primo',
         'DELIVERY', 'USD', 'https://example.invalid/primo-dd', 'DELIVERY|USD',
         TIMESTAMP '2026-12-08T17:05:00Z', 'doordash-v2', 'v2', 'approved',
         2, 2, 0, 0, 2, 2, 's3://synthetic/raw/dec08/dd/response.html', '{}',
         TIMESTAMP '2026-12-08T17:05:30Z', TIMESTAMP '2026-12-08T17:06:00Z', CAST(NULL AS TIMESTAMP)
) S
ON T.snapshot_id = S.snapshot_id
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.fact_menu_prices` T
USING (
  SELECT 'obs_1' AS observation_id, 'snap_nov18_ue' AS snapshot_id, 'mi_ue_burger' AS menu_item_id,
         'Burger' AS observed_name, 'burger' AS normalized_name, 1000 AS price_cents, 'USD' AS currency,
         'displayed' AS price_kind, CAST(NULL AS STRING) AS options_metadata, 'Entrees' AS category,
         TIMESTAMP '2026-11-18T17:00:00Z' AS observed_at
  UNION ALL
  SELECT 'obs_2', 'snap_nov18_ue', 'mi_ue_fries', 'Fries', 'fries', 600, 'USD', 'displayed', NULL, 'Sides', TIMESTAMP '2026-11-18T17:00:00Z'
  UNION ALL
  SELECT 'obs_3', 'snap_nov18_dd', 'mi_dd_burger', 'Burger', 'burger', 1100, 'USD', 'displayed', NULL, 'Entrees', TIMESTAMP '2026-11-18T17:05:00Z'
  UNION ALL
  SELECT 'obs_4', 'snap_nov18_dd', 'mi_dd_fries', 'Fries', 'fries', 400, 'USD', 'displayed', NULL, 'Sides', TIMESTAMP '2026-11-18T17:05:00Z'
  UNION ALL
  SELECT 'obs_5', 'snap_dec08_ue', 'mi_ue_burger', 'Burger', 'burger', 1200, 'USD', 'displayed', NULL, 'Entrees', TIMESTAMP '2026-12-08T17:00:00Z'
  UNION ALL
  SELECT 'obs_6', 'snap_dec08_ue', 'mi_ue_fries', 'Fries', 'fries', 650, 'USD', 'displayed', NULL, 'Sides', TIMESTAMP '2026-12-08T17:00:00Z'
  UNION ALL
  SELECT 'obs_7', 'snap_dec08_dd', 'mi_dd_burger', 'Burger', 'burger', 1300, 'USD', 'displayed', NULL, 'Entrees', TIMESTAMP '2026-12-08T17:05:00Z'
  UNION ALL
  SELECT 'obs_8', 'snap_dec08_dd', 'mi_dd_fries', 'Fries', 'fries', 450, 'USD', 'displayed', NULL, 'Sides', TIMESTAMP '2026-12-08T17:05:00Z'
) S
ON T.observation_id = S.observation_id
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.current_menus` T
USING (
  SELECT 'primo-too' AS source_id, 'snap_dec08_ue' AS snapshot_id, TIMESTAMP '2026-12-08T17:01:00Z' AS published_at
  UNION ALL
  SELECT 'primo-too-doordash', 'snap_dec08_dd', TIMESTAMP '2026-12-08T17:06:00Z'
) S
ON T.source_id = S.source_id
WHEN MATCHED THEN UPDATE SET snapshot_id = S.snapshot_id, published_at = S.published_at
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.upload_extractions` T
USING (
  SELECT 'sess_synth_1' AS session_id, 'upl_synth_a' AS upload_id,
         's3://synthetic/receipts/sess_synth_1/upl_synth_a.jpg' AS image_uri,
         TIMESTAMP '2026-11-18T18:05:00Z' AS uploaded_at,
         TIMESTAMP '2026-11-18T18:10:00Z' AS confirmed_at,
         CAST(NULL AS TIMESTAMP) AS image_deleted_at,
         'active' AS image_delete_status,
         'confirmed' AS extraction_status,
         '{}' AS raw_extraction_payload
) S
ON T.session_id = S.session_id AND T.upload_id = S.upload_id
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.fact_orders` T
USING (
  SELECT 'ord_synth_1' AS order_id, 'sess_synth_1' AS session_id,
         'primo-too-amherst' AS restaurant_id, 'Primo Too' AS original_restaurant_text,
         'ubereats' AS provider, 'UE-SYNTH-9001' AS provider_reference,
         DATE '2026-11-18' AS order_date, CAST(NULL AS TIMESTAMP) AS order_at,
         'date' AS date_precision, 'Nov 18, 2026' AS order_date_text,
         'USD' AS currency, 3200 AS total_cents,
         'v_synth_1' AS input_version, TIMESTAMP '2026-11-18T18:10:00Z' AS updated_at
) S
ON T.order_id = S.order_id
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.upload_orders` T
USING (
  SELECT 'sess_synth_1' AS session_id, 'upl_synth_a' AS upload_id,
         'ord_synth_1' AS order_id, TIMESTAMP '2026-11-18T18:10:00Z' AS linked_at
) S
ON T.session_id = S.session_id AND T.upload_id = S.upload_id AND T.order_id = S.order_id
WHEN NOT MATCHED THEN INSERT ROW;

MERGE `{project}.{dataset}.fact_order_items` T
USING (
  SELECT 'line_synth_1' AS line_id, 'ord_synth_1' AS order_id, 1 AS line_number,
         'Burger' AS original_name, 'burger' AS normalized_name, 2 AS quantity,
         2400 AS receipt_amount_cents, 'line' AS amount_basis,
         CAST(NULL AS INT64) AS confirmed_unit_cents, 2400 AS confirmed_line_cents
  UNION ALL
  SELECT 'line_synth_2', 'ord_synth_1', 2, 'Fries', 'fries', 1, 500, 'line', NULL, 500
) S
ON T.line_id = S.line_id
WHEN NOT MATCHED THEN INSERT ROW;

COMMIT TRANSACTION;
