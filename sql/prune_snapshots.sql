-- Transactional warehouse snapshot retention prune, expiry ledger recording,
-- comparison cache invalidation, and S3 raw-object deletion queuing.

DECLARE prune_records ARRAY<STRUCT<
  snapshot_id STRING,
  raw_run_id STRING,
  source_id STRING,
  observed_at TIMESTAMP,
  raw_uri STRING,
  reason STRING
>>;
DECLARE prune_snapshot_ids ARRAY<STRING>;

BEGIN TRANSACTION;

SET prune_records = ARRAY(
  WITH evaluated AS (
    SELECT
      s.snapshot_id,
      s.raw_run_id,
      s.source_id,
      s.observed_at,
      DATE(s.observed_at, 'America/New_York') AS observed_date_ny,
      s.status,
      s.raw_uri,
      COALESCE(s.approved_at, s.created_at, s.observed_at) AS rank_ts,
      cm.snapshot_id IS NOT NULL AS is_current_menu,
      CASE
        WHEN s.status = 'approved' THEN ROW_NUMBER() OVER (
          PARTITION BY s.source_id, s.status
          ORDER BY s.observed_at DESC, COALESCE(s.approved_at, s.created_at) DESC, s.snapshot_id DESC
        )
        ELSE NULL
      END AS approved_recency_rank,
      CASE
        WHEN s.status = 'approved' THEN ROW_NUMBER() OVER (
          PARTITION BY s.source_id, s.status, DATE_TRUNC(DATE(s.observed_at, 'America/New_York'), WEEK(MONDAY))
          ORDER BY s.observed_at DESC, COALESCE(s.approved_at, s.created_at) DESC, s.snapshot_id DESC
        )
        ELSE NULL
      END AS weekly_rank
    FROM `{project}.{dataset}.menu_snapshots` s
    LEFT JOIN `{project}.{dataset}.current_menus` cm
      ON cm.snapshot_id = s.snapshot_id
  )
  SELECT AS STRUCT
    snapshot_id,
    raw_run_id,
    source_id,
    observed_at,
    raw_uri,
    IF(status = 'approved', 'retention_policy_unprotected', 'expired_non_approved_revision') AS reason
  FROM evaluated
  WHERE NOT is_current_menu
    AND NOT (status = 'approved' AND approved_recency_rank <= @latest_keep_count)
    AND NOT (
      status = 'approved'
      AND observed_date_ny >= DATE_SUB(@as_of_ny_date, INTERVAL @weekly_months MONTH)
      AND weekly_rank = 1
    )
    AND NOT (
      status != 'approved'
      AND rank_ts >= TIMESTAMP_SUB(@as_of_ts, INTERVAL @diagnostics_days DAY)
    )
);

SET prune_snapshot_ids = ARRAY(
  SELECT r.snapshot_id FROM UNNEST(prune_records) r
);

IF ARRAY_LENGTH(prune_snapshot_ids) > 0 THEN
  MERGE `{project}.{dataset}.snapshot_expiry_ledger` T
  USING (
    SELECT r.snapshot_id, r.raw_run_id, r.source_id, r.observed_at, r.reason
    FROM UNNEST(prune_records) r
  ) S
  ON T.snapshot_id = S.snapshot_id
  WHEN NOT MATCHED THEN INSERT (
    snapshot_id, raw_run_id, source_id, observed_at, reason, expired_at
  ) VALUES (
    S.snapshot_id, S.raw_run_id, S.source_id, S.observed_at, S.reason, CURRENT_TIMESTAMP()
  );

  DELETE FROM `{project}.{dataset}.fact_menu_prices`
  WHERE snapshot_id IN UNNEST(prune_snapshot_ids);

  DELETE FROM `{project}.{dataset}.menu_price_candidates`
  WHERE snapshot_id IN UNNEST(prune_snapshot_ids);

  DELETE FROM `{project}.{dataset}.menu_snapshots`
  WHERE snapshot_id IN UNNEST(prune_snapshot_ids);

  DELETE FROM `{project}.{dataset}.comparison_results`
  WHERE ubereats_snapshot_id IN UNNEST(prune_snapshot_ids)
     OR doordash_snapshot_id IN UNNEST(prune_snapshot_ids);

  -- Queue S3 raw-object prefixes only when no remaining menu_snapshots row shares raw_run_id.
  INSERT INTO `{project}.{dataset}.raw_deletion_queue` (
    queue_id, raw_run_id, source_id, s3_prefix, raw_uri, status,
    attempt_count, last_error, queued_at, deleted_at
  )
  SELECT
    TO_HEX(SHA256(CONCAT(candidates.raw_run_id, '|', candidates.source_id))),
    candidates.raw_run_id,
    candidates.source_id,
    candidates.s3_prefix,
    candidates.raw_uri,
    'pending',
    0,
    NULL,
    CURRENT_TIMESTAMP(),
    NULL
  FROM (
    SELECT
      r.raw_run_id,
      MIN(r.source_id) AS source_id,
      MIN(
        IF(
          REGEXP_CONTAINS(REGEXP_REPLACE(r.raw_uri, r'^s3://[^/]+/', ''), r'/'),
          REGEXP_REPLACE(r.raw_uri, r'/[^/]+$', ''),
          r.raw_uri
        )
      ) AS s3_prefix,
      MIN(r.raw_uri) AS raw_uri
    FROM UNNEST(prune_records) r
    WHERE r.raw_uri IS NOT NULL
      AND STARTS_WITH(r.raw_uri, 's3://')
    GROUP BY r.raw_run_id
  ) candidates
  WHERE NOT EXISTS (
    SELECT 1 FROM `{project}.{dataset}.menu_snapshots` keep
    WHERE keep.raw_run_id = candidates.raw_run_id
  )
    AND NOT EXISTS (
      SELECT 1 FROM `{project}.{dataset}.raw_deletion_queue` q
      WHERE q.raw_run_id = candidates.raw_run_id
    );
END IF;

-- Clean up failed-attempt diagnostics older than the configured grace period.
DELETE FROM `{project}.{dataset}.ingestion_attempts`
WHERE attempted_at < TIMESTAMP_SUB(@as_of_ts, INTERVAL @diagnostics_days DAY);

COMMIT TRANSACTION;
