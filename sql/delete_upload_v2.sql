DECLARE candidate_order_ids ARRAY<STRING>;

BEGIN TRANSACTION;

SET candidate_order_ids = ARRAY(
  SELECT order_id
  FROM `{project}.{dataset}.upload_orders`
  WHERE session_id = @session AND upload_id = @upload
);

DELETE FROM `{project}.{dataset}.upload_orders`
WHERE session_id = @session AND upload_id = @upload;

DELETE FROM `{project}.{dataset}.upload_extractions`
WHERE session_id = @session AND upload_id = @upload;

-- Remove an order and its lines only if no other upload still references it.
DELETE FROM `{project}.{dataset}.fact_order_items`
WHERE order_id IN UNNEST(candidate_order_ids)
  AND order_id NOT IN (
    SELECT order_id FROM `{project}.{dataset}.upload_orders`
    WHERE session_id = @session
  );

DELETE FROM `{project}.{dataset}.comparison_results`
WHERE order_id IN UNNEST(candidate_order_ids)
  AND order_id NOT IN (
    SELECT order_id FROM `{project}.{dataset}.upload_orders`
    WHERE session_id = @session
  );

DELETE FROM `{project}.{dataset}.fact_orders`
WHERE session_id = @session
  AND order_id IN UNNEST(candidate_order_ids)
  AND order_id NOT IN (
    SELECT order_id FROM `{project}.{dataset}.upload_orders`
    WHERE session_id = @session
  );

COMMIT TRANSACTION;
