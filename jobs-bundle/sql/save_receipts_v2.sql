DECLARE prev_order_ids ARRAY<STRING>;
DECLARE staged_order_ids ARRAY<STRING>;
DECLARE collision_count INT64 DEFAULT 0;

BEGIN TRANSACTION;

-- Ensure duplicate provider references never collide with another existing order_id.
SET collision_count = (
  SELECT COUNT(*)
  FROM `{project}.{dataset}.fact_orders` existing
  JOIN UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@orders))) staged
    ON LOWER(existing.provider) = LOWER(JSON_VALUE(staged, '$.provider'))
   AND existing.provider_reference = JSON_VALUE(staged, '$.provider_reference')
  WHERE existing.session_id = @session
    AND existing.provider IS NOT NULL
    AND existing.provider_reference IS NOT NULL
    AND existing.order_id != JSON_VALUE(staged, '$.order_id')
);

IF collision_count > 0 THEN
  RAISE USING MESSAGE = 'Provider order reference collides with another existing order.';
END IF;

-- Record confirmation separately from extracted facts while preserving initial uploaded_at.
MERGE `{project}.{dataset}.upload_extractions` T
USING (SELECT @session AS session_id, @upload AS upload_id) S
ON T.session_id = S.session_id AND T.upload_id = S.upload_id
WHEN MATCHED THEN UPDATE SET
  image_uri = COALESCE(@uri, T.image_uri),
  confirmed_at = CURRENT_TIMESTAMP(),
  extraction_status = 'confirmed',
  raw_extraction_payload = @payload
WHEN NOT MATCHED THEN INSERT (
  session_id, upload_id, image_uri, uploaded_at, confirmed_at,
  image_deleted_at, image_delete_status, extraction_status, raw_extraction_payload
) VALUES (
  @session, @upload, @uri, CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(),
  NULL, NULL, 'confirmed', @payload
);

SET prev_order_ids = ARRAY(
  SELECT order_id
  FROM `{project}.{dataset}.upload_orders`
  WHERE session_id = @session AND upload_id = @upload
);

SET staged_order_ids = ARRAY(
  SELECT JSON_VALUE(o, '$.order_id')
  FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@orders))) o
);

-- Replace upload_orders links only for this upload so shared orders keep other upload links.
DELETE FROM `{project}.{dataset}.upload_orders`
WHERE session_id = @session AND upload_id = @upload;

INSERT INTO `{project}.{dataset}.upload_orders` (session_id, upload_id, order_id, linked_at)
SELECT DISTINCT @session, @upload, JSON_VALUE(o, '$.order_id'), CURRENT_TIMESTAMP()
FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@orders))) o;

-- Upsert confirmed orders in place without overwriting order_id or creating duplicate versions.
MERGE `{project}.{dataset}.fact_orders` T
USING (
  SELECT DISTINCT
    JSON_VALUE(o, '$.order_id') AS order_id,
    JSON_VALUE(o, '$.restaurant_id') AS restaurant_id,
    JSON_VALUE(o, '$.original_restaurant_text') AS original_restaurant_text,
    JSON_VALUE(o, '$.provider') AS provider,
    JSON_VALUE(o, '$.provider_reference') AS provider_reference,
    SAFE_CAST(JSON_VALUE(o, '$.order_date') AS DATE) AS order_date,
    SAFE_CAST(JSON_VALUE(o, '$.order_at') AS TIMESTAMP) AS order_at,
    JSON_VALUE(o, '$.date_precision') AS date_precision,
    JSON_VALUE(o, '$.order_date_text') AS order_date_text,
    JSON_VALUE(o, '$.currency') AS currency,
    SAFE_CAST(JSON_VALUE(o, '$.total_cents') AS INT64) AS total_cents,
    JSON_VALUE(o, '$.input_version') AS input_version
  FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@orders))) o
) S
ON T.session_id = @session AND T.order_id = S.order_id
WHEN MATCHED THEN UPDATE SET
  restaurant_id = S.restaurant_id,
  original_restaurant_text = S.original_restaurant_text,
  provider = S.provider,
  provider_reference = S.provider_reference,
  order_date = S.order_date,
  order_at = S.order_at,
  date_precision = S.date_precision,
  order_date_text = S.order_date_text,
  currency = S.currency,
  total_cents = S.total_cents,
  input_version = S.input_version,
  updated_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (
  order_id, session_id, restaurant_id, original_restaurant_text, provider,
  provider_reference, order_date, order_at, date_precision, order_date_text,
  currency, total_cents, input_version, updated_at
) VALUES (
  S.order_id, @session, S.restaurant_id, S.original_restaurant_text, S.provider,
  S.provider_reference, S.order_date, S.order_at, S.date_precision, S.order_date_text,
  S.currency, S.total_cents, S.input_version, CURRENT_TIMESTAMP()
);

-- Delete item lines for updated orders or orders orphaned after this upload link changed.
DELETE FROM `{project}.{dataset}.fact_order_items`
WHERE order_id IN UNNEST(staged_order_ids)
   OR (
     order_id IN UNNEST(prev_order_ids)
     AND order_id NOT IN (
       SELECT order_id FROM `{project}.{dataset}.upload_orders`
       WHERE session_id = @session
     )
   );

INSERT INTO `{project}.{dataset}.fact_order_items` (
  line_id, order_id, line_number, original_name, normalized_name, quantity,
  receipt_amount_cents, amount_basis, confirmed_unit_cents, confirmed_line_cents
)
SELECT
  JSON_VALUE(it, '$.line_id') AS line_id,
  JSON_VALUE(it, '$.order_id') AS order_id,
  SAFE_CAST(JSON_VALUE(it, '$.line_number') AS INT64) AS line_number,
  JSON_VALUE(it, '$.original_name') AS original_name,
  JSON_VALUE(it, '$.normalized_name') AS normalized_name,
  SAFE_CAST(JSON_VALUE(it, '$.quantity') AS INT64) AS quantity,
  SAFE_CAST(JSON_VALUE(it, '$.receipt_amount_cents') AS INT64) AS receipt_amount_cents,
  JSON_VALUE(it, '$.amount_basis') AS amount_basis,
  SAFE_CAST(JSON_VALUE(it, '$.confirmed_unit_cents') AS INT64) AS confirmed_unit_cents,
  SAFE_CAST(JSON_VALUE(it, '$.confirmed_line_cents') AS INT64) AS confirmed_line_cents
FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@items))) it;

-- Invalidate cached comparisons for updated or orphaned orders.
DELETE FROM `{project}.{dataset}.comparison_results`
WHERE order_id IN UNNEST(staged_order_ids)
   OR (
     order_id IN UNNEST(prev_order_ids)
     AND order_id NOT IN (
       SELECT order_id FROM `{project}.{dataset}.upload_orders`
       WHERE session_id = @session
     )
   );

-- Remove order header only if no remaining upload_orders links reference it.
DELETE FROM `{project}.{dataset}.fact_orders`
WHERE session_id = @session
  AND order_id IN UNNEST(prev_order_ids)
  AND order_id NOT IN (
    SELECT order_id FROM `{project}.{dataset}.upload_orders`
    WHERE session_id = @session
  );

COMMIT TRANSACTION;
