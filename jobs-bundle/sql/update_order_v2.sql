DECLARE existing_count INT64 DEFAULT 0;
DECLARE ref_collision_count INT64 DEFAULT 0;

BEGIN TRANSACTION;

SET existing_count = (
  SELECT COUNT(*)
  FROM `{project}.{dataset}.fact_orders`
  WHERE session_id = @session AND order_id = @order_id
);

IF existing_count = 0 THEN
  RAISE USING MESSAGE = 'Order not found for session.';
END IF;

IF @provider IS NOT NULL AND @provider_reference IS NOT NULL THEN
  SET ref_collision_count = (
    SELECT COUNT(*)
    FROM `{project}.{dataset}.fact_orders`
    WHERE session_id = @session
      AND order_id != @order_id
      AND LOWER(provider) = LOWER(@provider)
      AND provider_reference = @provider_reference
  );
  IF ref_collision_count > 0 THEN
    RAISE USING MESSAGE = 'Provider order reference collides with another confirmed order.';
  END IF;
END IF;

-- Replace confirmed order values in place while preserving order_id.
UPDATE `{project}.{dataset}.fact_orders`
SET
  restaurant_id = @restaurant_id,
  original_restaurant_text = @original_restaurant_text,
  provider = @provider,
  provider_reference = @provider_reference,
  order_date = @order_date,
  order_at = @order_at,
  date_precision = @date_precision,
  order_date_text = @order_date_text,
  currency = @currency,
  total_cents = @total_cents,
  input_version = @input_version,
  updated_at = CURRENT_TIMESTAMP()
WHERE session_id = @session AND order_id = @order_id;

DELETE FROM `{project}.{dataset}.fact_order_items`
WHERE order_id = @order_id;

INSERT INTO `{project}.{dataset}.fact_order_items` (
  line_id, order_id, line_number, original_name, normalized_name, quantity,
  receipt_amount_cents, amount_basis, confirmed_unit_cents, confirmed_line_cents
)
SELECT
  JSON_VALUE(it, '$.line_id') AS line_id,
  @order_id AS order_id,
  SAFE_CAST(JSON_VALUE(it, '$.line_number') AS INT64) AS line_number,
  JSON_VALUE(it, '$.original_name') AS original_name,
  JSON_VALUE(it, '$.normalized_name') AS normalized_name,
  SAFE_CAST(JSON_VALUE(it, '$.quantity') AS INT64) AS quantity,
  SAFE_CAST(JSON_VALUE(it, '$.receipt_amount_cents') AS INT64) AS receipt_amount_cents,
  JSON_VALUE(it, '$.amount_basis') AS amount_basis,
  SAFE_CAST(JSON_VALUE(it, '$.confirmed_unit_cents') AS INT64) AS confirmed_unit_cents,
  SAFE_CAST(JSON_VALUE(it, '$.confirmed_line_cents') AS INT64) AS confirmed_line_cents
FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@items))) it;

DELETE FROM `{project}.{dataset}.comparison_results`
WHERE order_id = @order_id;

COMMIT TRANSACTION;
