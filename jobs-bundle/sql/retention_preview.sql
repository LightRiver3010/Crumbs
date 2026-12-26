-- Read-only retention plan preview for Crumbs v2 snapshots.
-- Retains per source_id:
--   1. Latest @latest_keep_count (default 2) approved captures regardless of age
--   2. Latest approved capture in each Monday-start America/New_York week within @weekly_months (default 6) months
--   3. Any snapshot referenced by current_menus
-- Non-approved revisions (failed/superseded/staged) remain during the @diagnostics_days window.

WITH evaluated AS (
  SELECT
    s.snapshot_id,
    s.raw_run_id,
    s.source_id,
    s.restaurant_id,
    s.provider,
    s.observed_at,
    DATE(s.observed_at, 'America/New_York') AS observed_date_ny,
    DATE_TRUNC(DATE(s.observed_at, 'America/New_York'), WEEK(MONDAY)) AS ny_week_start,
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
),
decisions AS (
  SELECT
    *,
    CASE
      WHEN is_current_menu THEN TRUE
      WHEN status = 'approved' AND approved_recency_rank <= @latest_keep_count THEN TRUE
      WHEN status = 'approved'
           AND observed_date_ny >= DATE_SUB(@as_of_ny_date, INTERVAL @weekly_months MONTH)
           AND weekly_rank = 1 THEN TRUE
      WHEN status != 'approved'
           AND rank_ts >= TIMESTAMP_SUB(@as_of_ts, INTERVAL @diagnostics_days DAY) THEN TRUE
      ELSE FALSE
    END AS retain,
    CASE
      WHEN is_current_menu THEN 'current_menus_pointer'
      WHEN status = 'approved' AND approved_recency_rank <= @latest_keep_count THEN 'latest_approved_per_source'
      WHEN status = 'approved'
           AND observed_date_ny >= DATE_SUB(@as_of_ny_date, INTERVAL @weekly_months MONTH)
           AND weekly_rank = 1 THEN 'weekly_approved_within_window'
      WHEN status != 'approved'
           AND rank_ts >= TIMESTAMP_SUB(@as_of_ts, INTERVAL @diagnostics_days DAY) THEN 'diagnostic_grace_window'
      WHEN status = 'approved' THEN 'retention_policy_unprotected'
      ELSE 'expired_non_approved_revision'
    END AS decision_reason
  FROM evaluated
)
SELECT
  snapshot_id,
  raw_run_id,
  source_id,
  restaurant_id,
  provider,
  observed_at,
  observed_date_ny,
  ny_week_start,
  status,
  raw_uri,
  is_current_menu,
  retain,
  decision_reason,
  (
    NOT retain
    AND NOT EXISTS (
      SELECT 1
      FROM decisions d2
      WHERE d2.retain
        AND d2.raw_run_id = decisions.raw_run_id
    )
  ) AS raw_run_unused_after_prune
FROM decisions
ORDER BY source_id, observed_at DESC, snapshot_id;
