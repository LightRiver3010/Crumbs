"""Warehouse staging, validation tracking, and transactional publication for v2 menus."""
from datetime import datetime, timedelta, timezone
import json
import sys
import time
import uuid

from google.cloud import bigquery
from google.api_core import exceptions as api_exceptions

from menu_ingestion.validation import (
    deterministic_menu_item_id,
    deterministic_observation_id,
    normalize_item_name,
)
from shared.settings import RAW_DATASET, table_ref, validate_identifier, validate_project_id

MAX_BYTES_BILLED = 100 * 1024**2


def merge_rows(client, project, location, name, rows, key, *, dataset=RAW_DATASET, update_on_match=None):
    """Idempotently merge rows into `{project}.{dataset}.{name}` via an expiring staging table."""
    if not rows:
        raise ValueError(f"Cannot merge zero rows into {name}.")
    proj = validate_project_id(project)
    ds = validate_identifier(dataset, "dataset")
    tbl = validate_identifier(name, "table")
    key_cols = (key,) if isinstance(key, str) else tuple(key)
    if not key_cols:
        raise ValueError("Merge key must not be empty.")
    for k in key_cols:
        validate_identifier(k, "column")

    destination = table_ref(tbl, dataset=ds, project=proj, quoted=False)
    schema = client.get_table(destination).schema
    stage_id = f"{proj}.{ds}._stage_{uuid.uuid4().hex}"
    stage = bigquery.Table(stage_id, schema=schema)
    stage.expires = datetime.now(timezone.utc) + timedelta(days=1)
    client.create_table(stage)
    try:
        client.load_table_from_json(
            rows,
            stage_id,
            location=location,
            job_config=bigquery.LoadJobConfig(schema=schema, write_disposition="WRITE_EMPTY"),
        ).result(timeout=120)
        columns = list(rows[0])
        for col in columns:
            validate_identifier(col, "column")
        names = ", ".join(f"`{col}`" for col in columns)
        values = ", ".join(f"S.`{col}`" for col in columns)
        should_update = (name in ("ingestion_runs", "dim_restaurants", "current_menus")) if update_on_match is None else update_on_match
        non_keys = [col for col in columns if col not in key_cols]
        updates = ", ".join(f"T.`{col}`=S.`{col}`" for col in non_keys)
        matched = f"WHEN MATCHED THEN UPDATE SET {updates}" if (should_update and updates) else ""
        join_cond = " AND ".join(f"T.`{k}`=S.`{k}`" for k in key_cols)
        sql = f"""MERGE `{destination}` T USING `{stage_id}` S ON {join_cond}
        {matched}
        WHEN NOT MATCHED THEN INSERT ({names}) VALUES ({values})"""
        for attempt in range(3):
            try:
                client.query(
                    sql,
                    location=location,
                    job_config=bigquery.QueryJobConfig(maximum_bytes_billed=MAX_BYTES_BILLED),
                ).result(timeout=120)
                break
            except (api_exceptions.Aborted, api_exceptions.Conflict):
                if attempt == 2:
                    raise
                time.sleep(0.5 * (2**attempt))
    finally:
        try:
            client.delete_table(stage_id, not_found_ok=True)
        except Exception:
            print("Temporary staging table cleanup deferred to its 24-hour expiration.", file=sys.stderr)


def build_snapshot_header(
    snapshot_id,
    raw_run_id,
    manifest,
    cfg,
    parser_version,
    transform_version,
    report,
    *,
    status="staged",
    created_at=None,
):
    """Build a `menu_snapshots` row capturing source context, counts, and validation report."""
    now_iso = created_at or datetime.now(timezone.utc).isoformat()
    context = {
        "destination_context": manifest.get("destination_context"),
        "fetch_options": manifest.get("fetch_options"),
        "coverage": manifest.get("coverage"),
        "expected_heading": manifest.get("expected_heading", cfg.get("expected_heading")),
    }
    return {
        "snapshot_id": snapshot_id,
        "raw_run_id": raw_run_id,
        "source_id": cfg["id"],
        "restaurant_id": cfg["restaurant_id"],
        "provider": cfg["provider"],
        "provider_store_id": manifest.get("store_id", manifest.get("store_uuid", cfg["store_id"])),
        "fulfillment_mode": manifest["fulfillment_mode"],
        "currency": manifest["currency"],
        "source_url": manifest["source_url"],
        "source_context": json.dumps(context, sort_keys=True),
        "observed_at": manifest["observed_at"],
        "parser_version": parser_version,
        "transform_version": transform_version,
        "status": status,
        "detected_count": report["detected_count"],
        "deduplicated_count": report["deduplicated_count"],
        "excluded_option_count": report["excluded_option_count"],
        "failed_listing_count": report["failed_listing_count"],
        "staged_count": report["staged_count"],
        "final_count": report["final_count"],
        "raw_uri": manifest["raw_uri"],
        "validation_report": json.dumps(report, sort_keys=True),
        "created_at": now_iso,
        "approved_at": None,
        "superseded_at": None,
    }


def build_candidate_rows(snapshot_id, manifest, cfg, items, *, staged_at=None):
    """Convert validated parser items into `menu_price_candidates` staging rows."""
    now_iso = staged_at or datetime.now(timezone.utc).isoformat()
    provider_store_id = manifest.get("store_id", manifest.get("store_uuid", cfg["store_id"]))
    rows = []
    for item in items:
        menu_item_id = deterministic_menu_item_id(cfg["id"], cfg["provider"], item["source_item_id"])
        rows.append({
            "candidate_row_id": deterministic_observation_id(snapshot_id, menu_item_id),
            "snapshot_id": snapshot_id,
            "raw_run_id": manifest["run_id"],
            "source_id": cfg["id"],
            "restaurant_id": cfg["restaurant_id"],
            "provider": cfg["provider"],
            "provider_store_id": provider_store_id,
            "source_item_id": item["source_item_id"],
            "menu_item_id": menu_item_id,
            "observed_name": item["item_name"],
            "normalized_name": normalize_item_name(item["item_name"]),
            "price_cents": item["price_cents"],
            "currency": manifest["currency"],
            "price_kind": item.get("price_kind", "displayed"),
            "options_metadata": item.get("options_metadata"),
            "category": item.get("category"),
            "fulfillment_mode": manifest["fulfillment_mode"],
            "observed_at": manifest["observed_at"],
            "staged_at": now_iso,
        })
    return rows


def check_not_expired(client, project, dataset, location, snapshot_id, raw_run_id):
    """Refuse staging or replaying snapshots already recorded in the expiry ledger."""
    ledger = table_ref("snapshot_expiry_ledger", dataset=dataset, project=project)
    sql = f"""
    SELECT snapshot_id, reason
    FROM {ledger}
    WHERE snapshot_id = @snapshot_id OR raw_run_id = @raw_run_id
    LIMIT 1
    """
    params = [
        bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id),
        bigquery.ScalarQueryParameter("raw_run_id", "STRING", raw_run_id),
    ]
    rows = list(client.query(
        sql,
        location=location,
        job_config=bigquery.QueryJobConfig(query_parameters=params, maximum_bytes_billed=MAX_BYTES_BILLED),
    ).result(timeout=60))
    if rows:
        raise ValueError(f"Snapshot {snapshot_id} is barred by expiry ledger ({rows[0]['reason']}).")


def upsert_restaurant(client, project, dataset, location, cfg, *, updated_at=None):
    """Bootstrap or update one physical restaurant branch in `dim_restaurants`."""
    row = {
        "restaurant_id": cfg["restaurant_id"],
        "display_name": cfg.get("expected_heading") or cfg["restaurant_id"],
        "address": cfg.get("address"),
        "location_label": cfg.get("location_label") or cfg["restaurant_id"].rsplit("-", 1)[-1].title(),
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat(),
    }
    merge_rows(client, project, location, "dim_restaurants", [row], "restaurant_id", dataset=dataset, update_on_match=True)


def stage_candidate_snapshot(client, project, dataset, location, snapshot_header, candidate_rows):
    """Stage candidate listings and snapshot header idempotently without revoking approved snapshots."""
    snapshot_id = snapshot_header["snapshot_id"]
    raw_run_id = snapshot_header["raw_run_id"]
    check_not_expired(client, project, dataset, location, snapshot_id, raw_run_id)

    snap_table = table_ref("menu_snapshots", dataset=dataset, project=project)
    existing = list(client.query(
        f"SELECT status FROM {snap_table} WHERE snapshot_id = @snapshot_id LIMIT 1",
        location=location,
        job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id)],
            maximum_bytes_billed=MAX_BYTES_BILLED,
        ),
    ).result(timeout=60))
    if existing and existing[0]["status"] == "approved":
        # Preserve approved snapshot and candidate facts untouched on retries.
        return {"status": "already_approved", "staged_count": len(candidate_rows)}

    if candidate_rows:
        merge_rows(
            client,
            project,
            location,
            "menu_price_candidates",
            candidate_rows,
            ("snapshot_id", "menu_item_id"),
            dataset=dataset,
            update_on_match=False,
        )

    merge_rows(
        client,
        project,
        location,
        "menu_snapshots",
        [snapshot_header],
        "snapshot_id",
        dataset=dataset,
        update_on_match=True,
    )

    if not candidate_rows:
        return {"status": snapshot_header["status"], "staged_count": 0}

    cand_table = table_ref("menu_price_candidates", dataset=dataset, project=project)
    counts = list(client.query(
        f"""
        SELECT COUNT(*) AS n, COUNT(DISTINCT menu_item_id) AS unique_n
        FROM {cand_table}
        WHERE snapshot_id = @snapshot_id
        """,
        location=location,
        job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id)],
            maximum_bytes_billed=MAX_BYTES_BILLED,
        ),
    ).result(timeout=60))[0]
    if counts.n != len(candidate_rows) or counts.unique_n != len(candidate_rows):
        raise ValueError("Staged candidate count/uniqueness reconciliation failed.")
    return {"status": snapshot_header["status"], "staged_count": int(counts.n)}


def record_ingestion_attempt(
    client,
    project,
    dataset,
    location,
    *,
    raw_run_id,
    source_id,
    stage,
    status,
    snapshot_id=None,
    error_message=None,
    diagnostics_uri=None,
    attempted_at=None,
    finished_at=None,
):
    """Record an ingestion/validation attempt separately so failures never revoke approved snapshots."""
    now_iso = finished_at or datetime.now(timezone.utc).isoformat()
    row = {
        "attempt_id": str(uuid.uuid4()),
        "raw_run_id": raw_run_id,
        "snapshot_id": snapshot_id,
        "source_id": source_id,
        "stage": stage,
        "status": status,
        "error_message": error_message,
        "diagnostics_uri": diagnostics_uri,
        "attempted_at": attempted_at or now_iso,
        "finished_at": now_iso,
    }
    merge_rows(client, project, location, "ingestion_attempts", [row], "attempt_id", dataset=dataset, update_on_match=False)
    return row["attempt_id"]


def mark_snapshot_failed(client, project, dataset, location, snapshot_id, report):
    """Mark a non-approved snapshot header as failed; never revoke an already-approved snapshot."""
    snap_table = table_ref("menu_snapshots", dataset=dataset, project=project)
    sql = f"""
    UPDATE {snap_table}
    SET status = 'failed',
        failed_listing_count = @failed_count,
        validation_report = @report
    WHERE snapshot_id = @snapshot_id AND status != 'approved'
    """
    params = [
        bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id),
        bigquery.ScalarQueryParameter("failed_count", "INT64", int(report.get("failed_listing_count", 0))),
        bigquery.ScalarQueryParameter("report", "STRING", json.dumps(report, sort_keys=True)),
    ]
    client.query(
        sql,
        location=location,
        job_config=bigquery.QueryJobConfig(query_parameters=params, maximum_bytes_billed=MAX_BYTES_BILLED),
    ).result(timeout=60)


def approve_and_publish_snapshot(
    client,
    project,
    dataset,
    location,
    snapshot_id,
    *,
    replace_equal=False,
    verify_table="fact_menu_prices",
    max_retries=3,
):
    """Transactionally approve a validated snapshot and advance `current_menus` only when newer."""
    snap_table = table_ref("menu_snapshots", dataset=dataset, project=project)
    cand_table = table_ref(verify_table, dataset=dataset, project=project)
    curr_table = table_ref("current_menus", dataset=dataset, project=project)

    sql = f"""
    DECLARE target_source STRING;
    DECLARE target_raw_run STRING;
    DECLARE target_observed TIMESTAMP;
    DECLARE target_status STRING;
    DECLARE expected_count INT64;
    DECLARE actual_count INT64;
    DECLARE unique_items INT64;
    DECLARE current_snap STRING;
    DECLARE current_observed TIMESTAMP;

    BEGIN TRANSACTION;

    SET (target_source, target_raw_run, target_observed, target_status, expected_count) = (
      SELECT AS STRUCT source_id, raw_run_id, observed_at, status, staged_count
      FROM {snap_table}
      WHERE snapshot_id = @snapshot_id
    );

    IF target_source IS NULL THEN
      RAISE USING MESSAGE = 'Snapshot header not found.';
    END IF;
    IF target_status NOT IN ('staged', 'approved') THEN
      RAISE USING MESSAGE = CONCAT('Snapshot cannot be approved from status: ', target_status);
    END IF;

    SET (actual_count, unique_items) = (
      SELECT AS STRUCT COUNT(*), COUNT(DISTINCT menu_item_id)
      FROM {cand_table}
      WHERE snapshot_id = @snapshot_id
    );
    IF actual_count < 1 OR actual_count != expected_count OR unique_items != actual_count THEN
      RAISE USING MESSAGE = 'Snapshot row counts or uniqueness failed verification before approval.';
    END IF;

    UPDATE {snap_table}
    SET status = 'approved',
        approved_at = COALESCE(approved_at, CURRENT_TIMESTAMP()),
        final_count = actual_count
    WHERE snapshot_id = @snapshot_id;

    UPDATE {snap_table}
    SET status = 'superseded',
        superseded_at = COALESCE(superseded_at, CURRENT_TIMESTAMP())
    WHERE raw_run_id = target_raw_run
      AND snapshot_id != @snapshot_id
      AND status = 'approved';

    SET (current_snap, current_observed) = (
      SELECT AS STRUCT c.snapshot_id, s.observed_at
      FROM {curr_table} c
      JOIN {snap_table} s ON s.snapshot_id = c.snapshot_id
      WHERE c.source_id = target_source
    );

    IF current_snap IS NULL THEN
      INSERT INTO {curr_table} (source_id, snapshot_id, published_at)
      VALUES (target_source, @snapshot_id, CURRENT_TIMESTAMP());
    ELSEIF current_snap != @snapshot_id AND (
      target_observed > current_observed
      OR (@replace_equal AND target_observed = current_observed)
    ) THEN
      UPDATE {curr_table}
      SET snapshot_id = @snapshot_id,
          published_at = CURRENT_TIMESTAMP()
      WHERE source_id = target_source;
    END IF;

    COMMIT TRANSACTION;
    """
    params = [
        bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id),
        bigquery.ScalarQueryParameter("replace_equal", "BOOL", bool(replace_equal)),
    ]
    for attempt in range(max_retries):
        try:
            client.query(
                sql,
                location=location,
                job_config=bigquery.QueryJobConfig(query_parameters=params, maximum_bytes_billed=MAX_BYTES_BILLED),
            ).result(timeout=120)
            return
        except (api_exceptions.Aborted, api_exceptions.Conflict):
            if attempt == max_retries - 1:
                raise
            time.sleep(0.5 * (2**attempt))


def main(argv=None):
    """CLI entrypoint for Stage 4 Airflow / manual publication of a validated dbt snapshot."""
    import argparse
    from shared.bigquery import get_client
    from shared.locks import warehouse_mutation_lock
    from shared.settings import LOCATION, PROJECT, V2_DATASET, assert_dev_isolated

    ap = argparse.ArgumentParser(description="Approve and publish a validated v2 snapshot.")
    ap.add_argument("--snapshot-id", required=True)
    ap.add_argument("--project", default=PROJECT)
    ap.add_argument("--dataset", default=V2_DATASET)
    ap.add_argument("--location", default=LOCATION)
    ap.add_argument("--verify-table", default="fact_menu_prices")
    ap.add_argument("--replace-equal", action="store_true")
    ap.add_argument("--allow-nondev-dataset", action="store_true")
    args = ap.parse_args(argv)
    ds = validate_identifier(args.dataset, "dataset")
    if not args.allow_nondev_dataset:
        assert_dev_isolated(ds)
    client = get_client()
    with warehouse_mutation_lock():
        approve_and_publish_snapshot(
            client,
            validate_project_id(args.project),
            ds,
            args.location,
            args.snapshot_id,
            replace_equal=args.replace_equal,
            verify_table=args.verify_table,
        )
    print(f"PUBLISHED: snapshot {args.snapshot_id} approved in {args.project}.{ds} (verified {args.verify_table})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
