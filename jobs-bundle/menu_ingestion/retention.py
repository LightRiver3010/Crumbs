"""Automated snapshot retention pruning, raw S3 queue cleanup, and confirmation-aware receipt image expiry.

Retention policy:
- Menu snapshots: keep the union of the latest 2 approved captures per `source_id`
  (regardless of age), latest approved capture per Monday-start `America/New_York` week
  for up to 6 calendar months, and any snapshot pinned by `current_menus`. Non-approved
  revisions (`failed`, `superseded`, stale `staged`) keep a 7-day diagnostic window.
- Warehouse prune runs atomically before queuing unneeded S3 `raw_run_id` prefixes
  (protecting runs shared across retained snapshot revisions) and records `snapshot_expiry_ledger`.
- Receipt images: delete S3 object versions 3 days post-confirmation (`confirmed_at`) or
  7 days after upload if abandoned unconfirmed (`confirmed_at IS NULL`), while preserving
  structured `fact_orders` and `fact_order_items` forever.
"""
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import os
import sys
from zoneinfo import ZoneInfo

from google.cloud import bigquery

from shared.aws import session as aws_session
from shared.bigquery import get_client
from shared.locks import warehouse_mutation_lock
from shared.paths import ROOT
import shared.settings as settings
from shared.storage import delete_s3_uri_all_versions

NY_TZ = ZoneInfo("America/New_York")
UTC = timezone.utc
MAX_BYTES_BILLED = 200 * 1024**2


def retention_settings(
    *,
    latest_keep_count=None,
    weekly_months=None,
    diagnostics_days=None,
    confirmed_image_days=None,
    unconfirmed_image_days=None,
):
    """Load configurable retention windows from arguments or environment defaults."""
    def _int_val(explicit, env_name, default):
        if explicit is not None:
            value = int(explicit)
        else:
            raw = os.getenv(env_name)
            value = int(raw) if raw and raw.strip() else default
        if value < 0:
            raise ValueError(f"{env_name} must be >= 0.")
        return value

    return {
        "latest_keep_count": _int_val(latest_keep_count, "CRUMBS_RETENTION_LATEST_COUNT", 2),
        "weekly_months": _int_val(weekly_months, "CRUMBS_RETENTION_WEEKLY_MONTHS", 6),
        "diagnostics_days": _int_val(diagnostics_days, "CRUMBS_FAILED_DIAGNOSTICS_DAYS", 7),
        "confirmed_image_days": _int_val(confirmed_image_days, "CRUMBS_RECEIPT_CONFIRMED_DELETE_DAYS", 3),
        "unconfirmed_image_days": _int_val(unconfirmed_image_days, "CRUMBS_RECEIPT_UNCONFIRMED_DELETE_DAYS", 7),
    }


def _to_utc(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _subtract_calendar_months(ny_date: date, months: int) -> date:
    """Match BigQuery `DATE_SUB(d, INTERVAL N MONTH)` calendar-month arithmetic."""
    if months <= 0:
        return ny_date
    total_months = ny_date.year * 12 + (ny_date.month - 1) - months
    year, zero_month = divmod(total_months, 12)
    month = zero_month + 1
    day = ny_date.day
    while day >= 28:
        try:
            return date(year, month, day)
        except ValueError:
            day -= 1
    return date(year, month, day)


def _ny_week_monday(ny_date: date) -> date:
    return ny_date - timedelta(days=ny_date.weekday())


def compute_retention_plan(
    snapshot_rows,
    current_snapshot_ids,
    *,
    as_of=None,
    latest_keep_count=2,
    weekly_months=6,
    diagnostics_days=7,
):
    """Pure-Python mirror of `sql/retention_preview.sql` for deterministic planning & testing."""
    now_utc = _to_utc(as_of) or datetime.now(UTC)
    now_ny_date = now_utc.astimezone(NY_TZ).date()
    weekly_cutoff_ny = _subtract_calendar_months(now_ny_date, weekly_months)
    diag_cutoff_utc = now_utc - timedelta(days=diagnostics_days)
    pinned_ids = set(current_snapshot_ids or ())

    by_source_approved = defaultdict(list)
    by_source_week = defaultdict(list)
    for row in snapshot_rows:
        if (row.get("status") or "").strip().lower() == "approved":
            obs_utc = _to_utc(row["observed_at"])
            obs_ny = obs_utc.astimezone(NY_TZ).date()
            rank_ts = _to_utc(row.get("approved_at") or row.get("created_at")) or obs_utc
            sort_key = (obs_utc.timestamp(), rank_ts.timestamp(), str(row["snapshot_id"]))
            by_source_approved[row["source_id"]].append((sort_key, row))
            by_source_week[(row["source_id"], _ny_week_monday(obs_ny))].append((sort_key, row))

    keep_latest_ids = set()
    for items in by_source_approved.values():
        items.sort(key=lambda pair: pair[0], reverse=True)
        for _, r in items[:latest_keep_count]:
            keep_latest_ids.add(r["snapshot_id"])

    keep_weekly_ids = set()
    for items in by_source_week.values():
        items.sort(key=lambda pair: pair[0], reverse=True)
        winner = items[0][1]
        winner_ny = _to_utc(winner["observed_at"]).astimezone(NY_TZ).date()
        if winner_ny >= weekly_cutoff_ny:
            keep_weekly_ids.add(winner["snapshot_id"])

    keep = []
    prune = []
    retained_raw_runs = set()

    for row in snapshot_rows:
        sid = row["snapshot_id"]
        status = (row.get("status") or "").strip().lower()
        rank_ts = _to_utc(row.get("approved_at") or row.get("created_at") or row.get("observed_at"))
        if sid in pinned_ids:
            retain, reason = True, "current_menus_pointer"
        elif sid in keep_latest_ids:
            retain, reason = True, "latest_approved_per_source"
        elif sid in keep_weekly_ids:
            retain, reason = True, "weekly_approved_within_window"
        elif status != "approved" and rank_ts is not None and rank_ts >= diag_cutoff_utc:
            retain, reason = True, "diagnostic_grace_window"
        else:
            retain = False
            reason = "retention_policy_unprotected" if status == "approved" else "expired_non_approved_revision"

        entry = dict(row, retain=retain, decision_reason=reason)
        if retain:
            keep.append(entry)
            if row.get("raw_run_id"):
                retained_raw_runs.add(row["raw_run_id"])
        else:
            prune.append(entry)

    queue_raw_runs = {
        entry["raw_run_id"]
        for entry in prune
        if entry.get("raw_run_id") and entry["raw_run_id"] not in retained_raw_runs
    }
    return {
        "keep": keep,
        "prune": prune,
        "retained_raw_runs": retained_raw_runs,
        "queue_raw_runs": queue_raw_runs,
    }


def _policy_query_parameters(as_of_utc: datetime, cfg: dict):
    as_of_ny_date = as_of_utc.astimezone(NY_TZ).date()
    return [
        bigquery.ScalarQueryParameter("as_of_ts", "TIMESTAMP", as_of_utc),
        bigquery.ScalarQueryParameter("as_of_ny_date", "DATE", as_of_ny_date),
        bigquery.ScalarQueryParameter("weekly_months", "INT64", cfg["weekly_months"]),
        bigquery.ScalarQueryParameter("latest_keep_count", "INT64", cfg["latest_keep_count"]),
        bigquery.ScalarQueryParameter("diagnostics_days", "INT64", cfg["diagnostics_days"]),
    ]


def preview_retention(
    client,
    dataset,
    *,
    project=None,
    location=None,
    as_of=None,
    config=None,
):
    """Run read-only `sql/retention_preview.sql` and return per-snapshot retention decisions."""
    cfg = config or retention_settings()
    as_of_utc = _to_utc(as_of) or datetime.now(UTC)
    sql = settings.render_sql(ROOT / "sql/retention_preview.sql", project=project, dataset=dataset)
    job = bigquery.QueryJobConfig(
        query_parameters=_policy_query_parameters(as_of_utc, cfg),
        maximum_bytes_billed=MAX_BYTES_BILLED,
    )
    rows = [dict(r) for r in client.query(sql, location=location or settings.LOCATION, job_config=job).result(timeout=120)]
    return rows


def prune_warehouse_snapshots(
    client,
    dataset,
    *,
    project=None,
    location=None,
    as_of=None,
    config=None,
):
    """Atomically prune unprotected snapshots, record expiry ledger, invalidate caches, and queue S3 prefixes."""
    cfg = config or retention_settings()
    as_of_utc = _to_utc(as_of) or datetime.now(UTC)
    sql = settings.render_sql(ROOT / "sql/prune_snapshots.sql", project=project, dataset=dataset)
    job = bigquery.QueryJobConfig(
        query_parameters=_policy_query_parameters(as_of_utc, cfg),
        maximum_bytes_billed=MAX_BYTES_BILLED,
    )
    client.query(sql, location=location or settings.LOCATION, job_config=job).result(timeout=180)


def process_raw_deletion_queue(
    client,
    dataset,
    *,
    s3_client=None,
    project=None,
    location=None,
    max_items=200,
):
    """Retryably delete queued raw S3 run prefixes and mark `raw_deletion_queue` outcomes."""
    queue_table = settings.table_ref("raw_deletion_queue", dataset=dataset, project=project, role="v2", backend_version="v2")
    select_sql = f"""
    SELECT queue_id, raw_run_id, source_id, s3_prefix, raw_uri, attempt_count
    FROM {queue_table}
    WHERE status IN ('pending', 'failed')
    ORDER BY queued_at, queue_id
    LIMIT @max_items
    """
    rows = [
        dict(r)
        for r in client.query(
            select_sql,
            location=location or settings.LOCATION,
            job_config=bigquery.QueryJobConfig(
                query_parameters=[bigquery.ScalarQueryParameter("max_items", "INT64", max_items)],
                maximum_bytes_billed=MAX_BYTES_BILLED,
            ),
        ).result(timeout=60)
    ]
    if not rows:
        return {"processed": 0, "deleted": 0, "failed": 0, "objects_removed": 0}

    s3 = s3_client or aws_session(settings.DEFAULTS["region"], settings.DEFAULTS.get("profile")).client("s3")
    deleted = 0
    failed = 0
    objects_removed = 0

    for row in rows:
        target_uri = row.get("s3_prefix") or row.get("raw_uri")
        try:
            removed = delete_s3_uri_all_versions(target_uri, s3_client=s3, is_prefix=True)
            update_sql = f"""
            UPDATE {queue_table}
            SET status = 'deleted',
                attempt_count = COALESCE(attempt_count, 0) + 1,
                last_error = NULL,
                deleted_at = CURRENT_TIMESTAMP()
            WHERE queue_id = @queue_id
            """
            client.query(
                update_sql,
                location=location or settings.LOCATION,
                job_config=bigquery.QueryJobConfig(
                    query_parameters=[bigquery.ScalarQueryParameter("queue_id", "STRING", row["queue_id"])]
                ),
            ).result(timeout=60)
            deleted += 1
            objects_removed += removed
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {str(exc)[:240]}"
            fail_sql = f"""
            UPDATE {queue_table}
            SET status = 'failed',
                attempt_count = COALESCE(attempt_count, 0) + 1,
                last_error = @err
            WHERE queue_id = @queue_id
            """
            client.query(
                fail_sql,
                location=location or settings.LOCATION,
                job_config=bigquery.QueryJobConfig(
                    query_parameters=[
                        bigquery.ScalarQueryParameter("queue_id", "STRING", row["queue_id"]),
                        bigquery.ScalarQueryParameter("err", "STRING", err_msg),
                    ]
                ),
            ).result(timeout=60)
            failed += 1

    return {"processed": len(rows), "deleted": deleted, "failed": failed, "objects_removed": objects_removed}


def purge_expired_receipt_images(
    client,
    dataset,
    *,
    s3_client=None,
    project=None,
    location=None,
    as_of=None,
    config=None,
    max_items=500,
):
    """Delete S3 receipt PNG versions based on `confirmed_at` (3d) or unconfirmed `uploaded_at` (7d).

    Confirmed purchase rows in `fact_orders`, `fact_order_items`, and `upload_orders` stay untouched.
    """
    cfg = config or retention_settings()
    as_of_utc = _to_utc(as_of) or datetime.now(UTC)
    uploads_table = settings.table_ref(
        "upload_extractions", dataset=dataset, project=project, role="v2", backend_version="v2"
    )
    select_sql = f"""
    SELECT session_id, upload_id, image_uri, uploaded_at, confirmed_at
    FROM {uploads_table}
    WHERE image_uri IS NOT NULL
      AND image_deleted_at IS NULL
      AND (
        (confirmed_at IS NOT NULL AND confirmed_at <= TIMESTAMP_SUB(@as_of_ts, INTERVAL @confirmed_days DAY))
        OR (confirmed_at IS NULL AND uploaded_at <= TIMESTAMP_SUB(@as_of_ts, INTERVAL @unconfirmed_days DAY))
      )
    ORDER BY uploaded_at, session_id, upload_id
    LIMIT @max_items
    """
    params = [
        bigquery.ScalarQueryParameter("as_of_ts", "TIMESTAMP", as_of_utc),
        bigquery.ScalarQueryParameter("confirmed_days", "INT64", cfg["confirmed_image_days"]),
        bigquery.ScalarQueryParameter("unconfirmed_days", "INT64", cfg["unconfirmed_image_days"]),
        bigquery.ScalarQueryParameter("max_items", "INT64", max_items),
    ]
    rows = [
        dict(r)
        for r in client.query(
            select_sql,
            location=location or settings.LOCATION,
            job_config=bigquery.QueryJobConfig(query_parameters=params, maximum_bytes_billed=MAX_BYTES_BILLED),
        ).result(timeout=60)
    ]
    if not rows:
        return {"candidates": 0, "deleted": 0, "failed": 0, "versions_removed": 0}

    s3 = s3_client or aws_session(settings.DEFAULTS["region"], settings.DEFAULTS.get("profile")).client("s3")
    deleted = 0
    failed = 0
    versions_removed = 0

    for row in rows:
        mark_params = [
            bigquery.ScalarQueryParameter("session_id", "STRING", row["session_id"]),
            bigquery.ScalarQueryParameter("upload_id", "STRING", row["upload_id"]),
        ]
        try:
            removed = delete_s3_uri_all_versions(row["image_uri"], s3_client=s3, is_prefix=False)
            ok_sql = f"""
            UPDATE {uploads_table}
            SET image_deleted_at = CURRENT_TIMESTAMP(),
                image_delete_status = 'deleted'
            WHERE session_id = @session_id AND upload_id = @upload_id
            """
            client.query(
                ok_sql,
                location=location or settings.LOCATION,
                job_config=bigquery.QueryJobConfig(query_parameters=mark_params),
            ).result(timeout=60)
            deleted += 1
            versions_removed += removed
        except Exception:
            fail_sql = f"""
            UPDATE {uploads_table}
            SET image_delete_status = 'failed'
            WHERE session_id = @session_id AND upload_id = @upload_id
            """
            client.query(
                fail_sql,
                location=location or settings.LOCATION,
                job_config=bigquery.QueryJobConfig(query_parameters=mark_params),
            ).result(timeout=60)
            failed += 1

    return {
        "candidates": len(rows),
        "deleted": deleted,
        "failed": failed,
        "versions_removed": versions_removed,
    }


def run_retention_cycle(
    *,
    dataset=None,
    project=None,
    location=None,
    allow_nondev_dataset=False,
    dry_run=False,
    as_of=None,
    config=None,
    client=None,
    s3_client=None,
):
    """Execute one serialized retention preview or prune + S3 expiry cycle."""
    target_dataset = settings.validate_identifier(dataset or settings.V2_DATASET, "dataset")
    if not allow_nondev_dataset:
        settings.assert_dev_isolated(target_dataset)
    target_project = settings.validate_project_id(project or settings.PROJECT)
    cfg = config or retention_settings()
    as_of_utc = _to_utc(as_of) or datetime.now(UTC)
    bq = client or get_client()

    if dry_run:
        decisions = preview_retention(
            bq, target_dataset, project=target_project, location=location, as_of=as_of_utc, config=cfg
        )
        return {
            "mode": "dry_run",
            "dataset": target_dataset,
            "retain_count": sum(1 for d in decisions if d["retain"]),
            "prune_count": sum(1 for d in decisions if not d["retain"]),
            "prune_snapshot_ids": [d["snapshot_id"] for d in decisions if not d["retain"]],
            "decisions": decisions,
        }

    with warehouse_mutation_lock():
        before = preview_retention(
            bq, target_dataset, project=target_project, location=location, as_of=as_of_utc, config=cfg
        )
        prune_warehouse_snapshots(
            bq, target_dataset, project=target_project, location=location, as_of=as_of_utc, config=cfg
        )
        raw_queue = process_raw_deletion_queue(
            bq, target_dataset, s3_client=s3_client, project=target_project, location=location
        )
        receipt_images = purge_expired_receipt_images(
            bq, target_dataset, s3_client=s3_client, project=target_project, location=location, as_of=as_of_utc, config=cfg
        )

    return {
        "mode": "apply",
        "dataset": target_dataset,
        "retain_count": sum(1 for d in before if d["retain"]),
        "prune_count": sum(1 for d in before if not d["retain"]),
        "raw_queue": raw_queue,
        "receipt_images": receipt_images,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Prune expired snapshots and S3 receipt/raw objects.")
    ap.add_argument("--dataset", default=settings.V2_DATASET, help="Target v2 BigQuery dataset.")
    ap.add_argument("--project", default=settings.PROJECT, help="GCP project ID.")
    ap.add_argument("--location", default=settings.LOCATION, help="BigQuery dataset location.")
    ap.add_argument("--dry-run", "--preview", action="store_true", dest="dry_run", help="Preview without mutating BigQuery or S3.")
    ap.add_argument("--allow-nondev-dataset", action="store_true", help="Allow targeting non-dev datasets after cutover.")
    ap.add_argument("--latest-count", type=int, default=None)
    ap.add_argument("--weekly-months", type=int, default=None)
    ap.add_argument("--diagnostics-days", type=int, default=None)
    ap.add_argument("--confirmed-image-days", type=int, default=None)
    ap.add_argument("--unconfirmed-image-days", type=int, default=None)
    args = ap.parse_args(argv)

    cfg = retention_settings(
        latest_keep_count=args.latest_count,
        weekly_months=args.weekly_months,
        diagnostics_days=args.diagnostics_days,
        confirmed_image_days=args.confirmed_image_days,
        unconfirmed_image_days=args.unconfirmed_image_days,
    )
    summary = run_retention_cycle(
        dataset=args.dataset,
        project=args.project,
        location=args.location,
        allow_nondev_dataset=args.allow_nondev_dataset,
        dry_run=args.dry_run,
        config=cfg,
    )
    print(json.dumps({k: v for k, v in summary.items() if k != "decisions"}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
