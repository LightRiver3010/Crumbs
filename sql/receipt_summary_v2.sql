SELECT
  COALESCE(r.display_name, o.original_restaurant_text, 'Unknown restaurant') AS restaurant,
  o.currency,
  COUNT(*) AS order_count,
  COUNT(o.total_cents) AS orders_with_known_total,
  SUM(o.total_cents) / 100.0 AS total_spent,
  AVG(o.total_cents) / 100.0 AS average_order_total
FROM `{project}.{dataset}.fact_orders` o
LEFT JOIN `{project}.{dataset}.dim_restaurants` r
  ON r.restaurant_id = o.restaurant_id
WHERE o.session_id = @session
GROUP BY restaurant, o.currency
ORDER BY order_count DESC;
