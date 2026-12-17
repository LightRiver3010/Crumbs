"""Stage 9 S3 backfill, dbt-equivalent BigQuery view/fact sync, receipt migration, and reconciliation.

Preserves legacy `raw`, `receipts`, and `analytics` datasets read-only during dev validation.
Replays existing immutable S3 snapshots without calling ZenRows, enforces strict v2
price-completeness rules (old `success_partial_coverage` does not imply v2 approval),
maps v1 `items_json` without guessing `amount_basis` or missing quantities, and checks
counts before any coordinated cutover.
"""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import re
import sys

from botocore.config import Config
from google.cloud import bigquery

from menu_comparison.catalog import configured_sources
from menu_comparison.restaurant import name_key, restaurant_label, restaurants
from menu_ingestion.ingest_menu import extract_snapshot, load_sources, manifest_store_id, read_s3
from menu_ingestion.menu_parsers import TRANSFORM_VERSION, VERSIONS
from menu_ingestion import publication
from menu_ingestion.validation import deterministic_snapshot_id, validate_candidate_snapshot
from receipt_extraction.deduplication import line_id, order_input_version
from receipt_extraction.repository import match_configured_restaurant_id
from receipt_extraction.schemas import canonical_provider
from shared.aws import session as aws_session
from shared.bigquery import get_client
from shared.locks import warehouse_mutation_lock
from shared.paths import ROOT
import shared.settings as settings

MAX_BYTES_BILLED = 200 * 1024**2
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _qualified(table: str, project: str, dataset: str) -> str:
    return settings.table_ref(table, dataset=dataset, project=project, role="v2", backend_version="v2")


def ensure_v2_tables(client, project: str, dataset: str, location: str, *, allow_nondev_dataset: bool = False):
    """Ensure all v2 BigQuery tables exist in `project.dataset`."""
    ddl = settings.render_sql(
        ROOT / "sql/setup_v2_tables.sql",
        project=project,
        dataset=dataset,
        location=location,
        dev_only=not allow_nondev_dataset,
    )
    client.query(ddl, location=location).result(timeout=120)


def sync_v2_views_and_facts(client, project: str, dataset: str, location: str, *, snapshot_id: str | None = None):
    """Materialize `stg_v2_menu_candidates`, `dim_menu_items`, `fact_menu_prices`, and `mart_current_menu`.

    Matches the exact semantics of Stage 3 dbt models when running locally without `dbt-bigquery`.
    """
    cand_tbl = _qualified("menu_price_candidates", project, dataset)
    snap_tbl = _qualified("menu_snapshots", project, dataset)
    exp_tbl = _qualified("snapshot_expiry_ledger", project, dataset)
    dim_items_tbl = _qualified("dim_menu_items", project, dataset)
    fact_prices_tbl = _qualified("fact_menu_prices", project, dataset)
    curr_tbl = _qualified("current_menus", project, dataset)
    rest_tbl = _qualified("dim_restaurants", project, dataset)
    stg_view = _qualified("stg_v2_menu_candidates", project, dataset)
    mart_view = _qualified("mart_current_menu", project, dataset)

    stg_sql = f"""
    CREATE OR REPLACE VIEW {stg_view} AS
    SELECT
      c.candidate_row_id,
      c.snapshot_id,
      c.raw_run_id,
      c.source_id,
      c.restaurant_id,
      c.provider,
      c.provider_store_id,
      c.source_item_id,
      c.menu_item_id,
      NULLIF(TRIM(c.observed_name), '') AS observed_name,
      NULLIF(TRIM(c.normalized_name), '') AS normalized_name,
      c.price_cents,
      c.currency,
      c.price_kind,
      NULLIF(TRIM(c.options_metadata), '') AS options_metadata,
      NULLIF(TRIM(c.category), '') AS category,
      c.fulfillment_mode,
      c.observed_at,
      c.staged_at,
      s.status AS snapshot_status
    FROM {cand_tbl} c
    JOIN {snap_tbl} s
      ON s.snapshot_id = c.snapshot_id
    LEFT JOIN {exp_tbl} e
      ON e.snapshot_id = c.snapshot_id
    WHERE e.snapshot_id IS NULL
      AND c.snapshot_id IS NOT NULL
      AND c.menu_item_id IS NOT NULL
      AND c.price_cents >= 0
      AND c.currency = 'USD'
      AND c.price_kind IN ('displayed', 'starting_price')
    """
    client.query(stg_sql, location=location).result(timeout=120)

    snap_filter = "AND snapshot_id = @snapshot_id" if snapshot_id else ""
    params = [bigquery.ScalarQueryParameter("snapshot_id", "STRING", snapshot_id)] if snapshot_id else []

    dim_merge_sql = f"""
    MERGE {dim_items_tbl} T
    USING (
      WITH scoped AS (
        SELECT *
        FROM {stg_view}
        WHERE snapshot_status IN ('staged', 'approved')
        {snap_filter}
      )
      SELECT
        menu_item_id,
        restaurant_id,
        provider,
        source_id,
        provider_store_id,
        source_item_id,
        fulfillment_mode,
        observed_name,
        observed_at,
        MIN(observed_at) OVER (PARTITION BY menu_item_id) AS batch_first_seen_at,
        MAX(observed_at) OVER (PARTITION BY menu_item_id) AS batch_last_seen_at
      FROM scoped
      QUALIFY ROW_NUMBER() OVER (
        PARTITION BY menu_item_id
        ORDER BY observed_at DESC, staged_at DESC, snapshot_id DESC
      ) = 1
    ) S
    ON T.menu_item_id = S.menu_item_id
    WHEN MATCHED THEN UPDATE SET
      current_display_name = IF(S.observed_at >= T.last_seen_at, S.observed_name, T.current_display_name),
      first_seen_at = LEAST(T.first_seen_at, S.batch_first_seen_at),
      last_seen_at = GREATEST(T.last_seen_at, S.batch_last_seen_at)
    WHEN NOT MATCHED THEN INSERT (
      menu_item_id, restaurant_id, provider, source_id, provider_store_id,
      source_item_id, fulfillment_mode, current_display_name, first_seen_at, last_seen_at
    ) VALUES (
      S.menu_item_id, S.restaurant_id, S.provider, S.source_id, S.provider_store_id,
      S.source_item_id, S.fulfillment_mode, S.observed_name, S.batch_first_seen_at, S.batch_last_seen_at
    )
    """
    client.query(
        dim_merge_sql,
        location=location,
        job_config=bigquery.QueryJobConfig(query_parameters=params, maximum_bytes_billed=MAX_BYTES_BILLED),
    ).result(timeout=180)

    fact_merge_sql = f"""
    MERGE {fact_prices_tbl} T
    USING (
      SELECT
        candidate_row_id AS observation_id,
        snapshot_id,
        menu_item_id,
        observed_name,
        normalized_name,
        price_cents,
        currency,
        price_kind,
        options_metadata,
        category,
        observed_at
      FROM {stg_view}
      WHERE snapshot_status IN ('staged', 'approved')
      {snap_filter}
    ) S
    ON T.observation_id = S.observation_id
    WHEN MATCHED THEN UPDATE SET
      observed_name = S.observed_name,
      normalized_name = S.normalized_name,
      price_cents = S.price_cents,
      currency = S.currency,
      price_kind = S.price_kind,
      options_metadata = S.options_metadata,
      category = S.category,
      observed_at = S.observed_at
    WHEN NOT MATCHED THEN INSERT (
      observation_id, snapshot_id, menu_item_id, observed_name, normalized_name,
      price_cents, currency, price_kind, options_metadata, category, observed_at
    ) VALUES (
      S.observation_id, S.snapshot_id, S.menu_item_id, S.observed_name, S.normalized_name,
      S.price_cents, S.currency, S.price_kind, S.options_metadata, S.category, S.observed_at
    )
    """
    client.query(
        fact_merge_sql,
        location=location,
        job_config=bigquery.QueryJobConfig(query_parameters=params, maximum_bytes_billed=MAX_BYTES_BILLED),
    ).result(timeout=180)

    mart_sql = f"""
    CREATE OR REPLACE VIEW {mart_view} AS
    SELECT
      cm.source_id,
      cm.snapshot_id,
      cm.published_at,
      s.raw_run_id,
      s.restaurant_id,
      r.display_name AS restaurant_display_name,
      s.provider,
      s.provider_store_id,
      s.fulfillment_mode,
      s.observed_at,
      s.source_url,
      s.status AS snapshot_status,
      p.observation_id,
      p.menu_item_id,
      mi.source_item_id,
      p.observed_name,
      p.normalized_name,
      p.price_cents,
      p.currency,
      p.price_kind,
      p.options_metadata,
      p.category
    FROM {curr_tbl} cm
    JOIN {snap_tbl} s
      ON s.snapshot_id = cm.snapshot_id
    JOIN {fact_prices_tbl} p
      ON p.snapshot_id = s.snapshot_id
    JOIN {dim_items_tbl} mi
      ON mi.menu_item_id = p.menu_item_id
    LEFT JOIN {rest_tbl} r
      ON r.restaurant_id = s.restaurant_id
    LEFT JOIN {exp_tbl} e
      ON e.snapshot_id = s.snapshot_id
    WHERE s.status = 'approved'
      AND e.snapshot_id IS NULL
    """
    client.query(mart_sql, location=location).result(timeout=120)


def clear_synthetic_seed(client, project: str, dataset: str, location: str):
    """Remove Stage 1 synthetic `snap_*` / `sess_synth_1` test rows cleanly before S3 backfill."""
    sql = f"""
    BEGIN TRANSACTION;
    DELETE FROM {_qualified("comparison_results", project, dataset)}
    WHERE order_id = 'ord_synth_1'
       OR ubereats_snapshot_id LIKE 'snap_%'
       OR doordash_snapshot_id LIKE 'snap_%';
    DELETE FROM {_qualified("current_menus", project, dataset)}
    WHERE snapshot_id LIKE 'snap_%';
    DELETE FROM {_qualified("fact_menu_prices", project, dataset)}
    WHERE snapshot_id LIKE 'snap_%';
    DELETE FROM {_qualified("menu_price_candidates", project, dataset)}
    WHERE snapshot_id LIKE 'snap_%';
    DELETE FROM {_qualified("menu_snapshots", project, dataset)}
    WHERE snapshot_id LIKE 'snap_%';
    DELETE FROM {_qualified("dim_menu_items", project, dataset)}
    WHERE menu_item_id LIKE 'mi_%';
    DELETE FROM {_qualified("fact_order_items", project, dataset)}
    WHERE order_id = 'ord_synth_1';
    DELETE FROM {_qualified("upload_orders", project, dataset)}
    WHERE session_id = 'sess_synth_1';
    DELETE FROM {_qualified("upload_extractions", project, dataset)}
    WHERE session_id = 'sess_synth_1';
    DELETE FROM {_qualified("fact_orders", project, dataset)}
    WHERE session_id = 'sess_synth_1';
    COMMIT TRANSACTION;
    """
    client.query(sql, location=location).result(timeout=120)


def list_s3_run_ids(s3_client, bucket: str, provider: str, source_id: str) -> list[str]:
    """List saved immutable raw run IDs under `raw/menus/{provider}/{source_id}/`."""
    prefix = f"raw/menus/{provider}/{source_id}/"
    run_ids = []
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
        for cp in page.get("CommonPrefixes", []):
            candidate = cp["Prefix"][len(prefix):].rstrip("/")
            if _UUID_RE.fullmatch(candidate):
                run_ids.append(candidate)
    return sorted(run_ids)


def backfill_sources(
    source_ids,
    *,
    dataset: str | None = None,
    project: str | None = None,
    location: str | None = None,
    allow_nondev_dataset: bool = False,
    clear_synthetic: bool = False,
    config_path=ROOT / "config/sources.json",
    client=None,
    s3_client=None,
):
    """Backfill saved S3 snapshots into v2 under strict completeness rules without ZenRows fetches."""
    target_dataset = settings.validate_identifier(dataset or settings.V2_DATASET, "dataset")
    if not allow_nondev_dataset:
        settings.assert_dev_isolated(target_dataset)
    target_project = settings.validate_project_id(project or settings.PROJECT)
    target_location = location or settings.LOCATION

    all_sources = load_sources(config_path)
    grouped = restaurants(all_sources)
    label_by_rid = {rid: restaurant_label(group) for rid, group in grouped.items()}
    requested_set = set(source_ids) if source_ids else None
    selected_sources = [s for s in all_sources if requested_set is None or s["id"] in requested_set]
    if requested_set is not None and len(selected_sources) != len(requested_set):
        found = {s["id"] for s in selected_sources}
        missing = sorted(requested_set - found)
        raise ValueError(f"Unknown or disabled source ID(s): {', '.join(missing)}")

    bq = client or get_client()
    s3 = s3_client or aws_session(settings.DEFAULTS["region"], settings.DEFAULTS.get("profile")).client(
        "s3",
        config=Config(connect_timeout=10, read_timeout=30, retries={"total_max_attempts": 3, "mode": "standard"}),
    )

    with warehouse_mutation_lock():
        ensure_v2_tables(
            bq, target_project, target_dataset, target_location, allow_nondev_dataset=allow_nondev_dataset
        )
        if clear_synthetic:
            clear_synthetic_seed(bq, target_project, target_dataset, target_location)

        snap_tbl = _qualified("menu_snapshots", target_project, target_dataset)
        exp_tbl = _qualified("snapshot_expiry_ledger", target_project, target_dataset)

        existing_status = {
            r["snapshot_id"]: r["status"]
            for r in bq.query(f"SELECT snapshot_id, status FROM {snap_tbl}", location=target_location).result(timeout=60)
        }
        expired_snapshots = {
            r["snapshot_id"]
            for r in bq.query(f"SELECT snapshot_id FROM {exp_tbl}", location=target_location).result(timeout=60)
        }
        expired_runs = {
            r["raw_run_id"]
            for r in bq.query(f"SELECT raw_run_id FROM {exp_tbl}", location=target_location).result(timeout=60)
        }

        report_by_source = {}
        for cfg in selected_sources:
            sid = cfg["id"]
            prov = cfg["provider"]
            parser_version = VERSIONS[prov]
            rid = cfg["restaurant_id"]
            publication.merge_rows(
                bq,
                target_project,
                target_location,
                "dim_restaurants",
                [{
                    "restaurant_id": rid,
                    "display_name": label_by_rid.get(rid, cfg.get("expected_heading") or rid),
                    "address": cfg.get("address"),
                    "location_label": cfg.get("location_label") or rid.rsplit("-", 1)[-1].title(),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }],
                "restaurant_id",
                dataset=target_dataset,
                update_on_match=True,
            )

            run_ids = list_s3_run_ids(s3, cfg["bucket"], prov, sid)
            parsed_valid = []
            failed_headers = []
            attempt_rows = []
            skipped_approved = 0
            skipped_expired = 0
            candidate_batch = []

            for run_id in run_ids:
                snapshot_id = deterministic_snapshot_id(run_id, parser_version, TRANSFORM_VERSION)
                if snapshot_id in expired_snapshots or run_id in expired_runs:
                    skipped_expired += 1
                    continue
                if existing_status.get(snapshot_id) == "approved":
                    skipped_approved += 1
                    continue

                prefix = f"raw/menus/{prov}/{sid}/{run_id}"
                manifest_key = f"{prefix}/manifest.json"
                raw_key = f"{prefix}/response.html"
                try:
                    manifest = json.loads(read_s3(s3, cfg["bucket"], manifest_key))
                    html_bytes = read_s3(s3, cfg["bucket"], raw_key)
                except Exception as exc:
                    now_iso = datetime.now(timezone.utc).isoformat()
                    attempt_rows.append({
                        "attempt_id": hashlib.sha256(f"backfill-read|{run_id}".encode()).hexdigest(),
                        "raw_run_id": run_id,
                        "snapshot_id": snapshot_id,
                        "source_id": sid,
                        "stage": "backfill_read_s3",
                        "status": "failed",
                        "error_message": f"{type(exc).__name__}: {str(exc)[:200]}",
                        "diagnostics_uri": f"s3://{cfg['bucket']}/{manifest_key}",
                        "attempted_at": now_iso,
                        "finished_at": now_iso,
                    })
                    continue

                try:
                    items, rejects, card_count = extract_snapshot(html_bytes, manifest, cfg)
                    val_report = validate_candidate_snapshot(manifest, cfg, items, rejects, card_count)
                except Exception as exc:
                    val_report = {
                        "passed": False,
                        "detected_count": 0,
                        "deduplicated_count": 0,
                        "excluded_option_count": 0,
                        "failed_listing_count": 1,
                        "staged_count": 0,
                        "final_count": 0,
                        "errors": [f"{type(exc).__name__}: {str(exc)[:200]}"],
                    }
                    items = []

                if not val_report["passed"]:
                    failed_headers.append(
                        publication.build_snapshot_header(
                            snapshot_id,
                            run_id,
                            manifest,
                            cfg,
                            parser_version,
                            TRANSFORM_VERSION,
                            val_report,
                            status="failed",
                        )
                    )
                    attempt_rows.append({
                        "attempt_id": hashlib.sha256(f"backfill-val|{snapshot_id}".encode()).hexdigest(),
                        "raw_run_id": run_id,
                        "snapshot_id": snapshot_id,
                        "source_id": sid,
                        "stage": "backfill_validate",
                        "status": "failed",
                        "error_message": "; ".join(val_report.get("errors") or ["validation_failed"])[:300],
                        "diagnostics_uri": manifest.get("raw_uri"),
                        "attempted_at": manifest.get("observed_at"),
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    })
                    continue

                header = publication.build_snapshot_header(
                    snapshot_id,
                    run_id,
                    manifest,
                    cfg,
                    parser_version,
                    TRANSFORM_VERSION,
                    val_report,
                    status="staged",
                )
                cands = publication.build_candidate_rows(snapshot_id, manifest, cfg, items)
                parsed_valid.append((manifest["observed_at"], header))
                candidate_batch.extend(cands)

            if failed_headers:
                publication.merge_rows(
                    bq,
                    target_project,
                    target_location,
                    "menu_snapshots",
                    failed_headers,
                    "snapshot_id",
                    dataset=target_dataset,
                    update_on_match=True,
                )
            if attempt_rows:
                publication.merge_rows(
                    bq,
                    target_project,
                    target_location,
                    "ingestion_attempts",
                    attempt_rows,
                    "attempt_id",
                    dataset=target_dataset,
                    update_on_match=False,
                )

            approved_count = 0
            latest_published_id = None
            if parsed_valid:
                parsed_valid.sort(key=lambda pair: (pair[0], pair[1]["snapshot_id"]))
                valid_headers = [pair[1] for pair in parsed_valid]
                # Deduplicate staged candidate writes cleanly then stage snapshot headers.
                if candidate_batch:
                    publication.merge_rows(
                        bq,
                        target_project,
                        target_location,
                        "menu_price_candidates",
                        candidate_batch,
                        ("snapshot_id", "menu_item_id"),
                        dataset=target_dataset,
                        update_on_match=False,
                    )
                publication.merge_rows(
                    bq,
                    target_project,
                    target_location,
                    "menu_snapshots",
                    valid_headers,
                    "snapshot_id",
                    dataset=target_dataset,
                    update_on_match=True,
                )
                # Build dim_menu_items & fact_menu_prices cleanly before approving.
                sync_v2_views_and_facts(bq, target_project, target_dataset, target_location)

                # Approve valid historical snapshots after fact_menu_prices reconciliation,
                # advancing current_menus only via approve_and_publish_snapshot on the newest one.
                staged_ids = [h["snapshot_id"] for h in valid_headers]
                fact_tbl = _qualified("fact_menu_prices", target_project, target_dataset)
                counts_rows = list(
                    bq.query(
                        f"""
                        SELECT snapshot_id, COUNT(*) AS n, COUNT(DISTINCT menu_item_id) AS unique_n
                        FROM {fact_tbl}
                        WHERE snapshot_id IN UNNEST(@ids)
                        GROUP BY snapshot_id
                        """,
                        location=target_location,
                        job_config=bigquery.QueryJobConfig(
                            query_parameters=[bigquery.ArrayQueryParameter("ids", "STRING", staged_ids)],
                            maximum_bytes_billed=MAX_BYTES_BILLED,
                        ),
                    ).result(timeout=120)
                )
                counts_map = {r["snapshot_id"]: (int(r["n"]), int(r["unique_n"])) for r in counts_rows}
                for h in valid_headers:
                    n, u = counts_map.get(h["snapshot_id"], (0, 0))
                    if n < 1 or n != h["staged_count"] or u != n:
                        raise ValueError(
                            f"Fact reconciliation failed for backfill snapshot {h['snapshot_id']}: expected {h['staged_count']}, got {n} ({u} unique)."
                        )

                if len(valid_headers) > 1:
                    older_ids = [h["snapshot_id"] for h in valid_headers[:-1]]
                    approve_older_sql = f"""
                    UPDATE {snap_tbl} s
                    SET status = 'approved',
                        approved_at = COALESCE(approved_at, CURRENT_TIMESTAMP()),
                        final_count = staged_count
                    WHERE snapshot_id IN UNNEST(@ids)
                    """
                    bq.query(
                        approve_older_sql,
                        location=target_location,
                        job_config=bigquery.QueryJobConfig(
                            query_parameters=[bigquery.ArrayQueryParameter("ids", "STRING", older_ids)],
                            maximum_bytes_billed=MAX_BYTES_BILLED,
                        ),
                    ).result(timeout=120)
                    approved_count += len(older_ids)

                newest_id = valid_headers[-1]["snapshot_id"]
                publication.approve_and_publish_snapshot(
                    bq,
                    target_project,
                    target_dataset,
                    target_location,
                    newest_id,
                    verify_table="fact_menu_prices",
                )
                approved_count += 1
                latest_published_id = newest_id
            else:
                sync_v2_views_and_facts(bq, target_project, target_dataset, target_location)

            report_by_source[sid] = {
                "source_id": sid,
                "provider": prov,
                "restaurant_id": rid,
                "total_s3_runs": len(run_ids),
                "newly_approved": approved_count,
                "skipped_already_approved": skipped_approved,
                "skipped_expired": skipped_expired,
                "failed_v2_completeness": len(failed_headers),
                "read_errors": len(attempt_rows) - len(failed_headers),
                "latest_published_snapshot_id": latest_published_id,
            }

    return report_by_source


def map_v1_order_row_to_v2(row: dict, *, sources=None):
    """Map one v1 `receipts.user_orders` row into normalized v2 records without guessing unknowns."""
    order_id_val = row["order_id"]
    session_id_val = row["session_id"]
    orig_restaurant = row.get("restaurant")
    rid = match_configured_restaurant_id(orig_restaurant, sources=sources)
    raw_prov = row.get("provider")
    provider_val = canonical_provider(raw_prov) or (raw_prov.strip() if isinstance(raw_prov, str) and raw_prov.strip() else None)
    order_date_val = row.get("order_date")
    order_date_iso = order_date_val.isoformat() if hasattr(order_date_val, "isoformat") else order_date_val
    saved_at_val = row.get("saved_at")
    saved_at_iso = saved_at_val.isoformat() if hasattr(saved_at_val, "isoformat") else saved_at_val

    raw_items = row.get("items_json")
    items = json.loads(raw_items or "[]") if isinstance(raw_items, str) else list(raw_items or [])
    mapped_items = []
    for idx, item in enumerate(items, start=1):
        orig_name = item.get("name") or ""
        qty = item.get("quantity")
        clean_qty = qty if type(qty) is int and qty >= 1 else None
        amt = item.get("price_cents")
        clean_amt = amt if type(amt) is int and amt >= 0 else None
        # Stage 9 rule: preserve unknown price meaning rather than guessing unit vs. line.
        basis = item.get("amount_basis") if item.get("amount_basis") in ("unit", "line") else "unknown"
        mapped_items.append({
            "line_id": line_id(order_id_val, idx),
            "order_id": order_id_val,
            "line_number": idx,
            "original_name": orig_name,
            "normalized_name": name_key(orig_name),
            "quantity": clean_qty,
            "receipt_amount_cents": clean_amt,
            "amount_basis": basis,
            "confirmed_unit_cents": None,
            "confirmed_line_cents": None,
        })

    order_row = {
        "order_id": order_id_val,
        "session_id": session_id_val,
        "restaurant_id": rid,
        "original_restaurant_text": orig_restaurant,
        "provider": provider_val,
        "provider_reference": row.get("order_reference"),
        "order_date": order_date_iso,
        "order_at": None,
        "date_precision": "date" if order_date_iso else "unknown",
        "order_date_text": None,
        "currency": row.get("currency"),
        "total_cents": row.get("total_cents"),
        "updated_at": saved_at_iso,
        "upload_id": row.get("upload_id"),
    }
    order_row["input_version"] = order_input_version({**order_row, "items": mapped_items})
    return order_row, mapped_items


def migrate_v1_receipts_to_v2(
    *,
    dataset: str | None = None,
    v1_receipts_dataset: str | None = None,
    project: str | None = None,
    location: str | None = None,
    allow_nondev_dataset: bool = False,
    client=None,
):
    """Idempotently migrate v1 `receipts.upload_extractions` and `receipts.user_orders` into v2."""
    target_dataset = settings.validate_identifier(dataset or settings.V2_DATASET, "dataset")
    if not allow_nondev_dataset:
        settings.assert_dev_isolated(target_dataset)
    src_receipts = settings.validate_identifier(v1_receipts_dataset or settings.RECEIPTS_DATASET, "dataset")
    target_project = settings.validate_project_id(project or settings.PROJECT)
    target_location = location or settings.LOCATION
    bq = client or get_client()

    with warehouse_mutation_lock():
        ensure_v2_tables(
            bq, target_project, target_dataset, target_location, allow_nondev_dataset=allow_nondev_dataset
        )
        v1_uploads_tbl = f"`{target_project}.{src_receipts}.upload_extractions`"
        v1_orders_tbl = f"`{target_project}.{src_receipts}.user_orders`"

        upload_rows = [
            dict(r)
            for r in bq.query(
                f"SELECT session_id, upload_id, raw_uri, confirmed_payload, saved_at FROM {v1_uploads_tbl}",
                location=target_location,
            ).result(timeout=60)
        ]
        order_rows_raw = [
            dict(r)
            for r in bq.query(
                f"""
                SELECT session_id, upload_id, order_id, restaurant, provider, order_reference,
                       order_date, total_cents, currency, items_json, saved_at
                FROM {v1_orders_tbl}
                """,
                location=target_location,
            ).result(timeout=60)
        ]

        sources = configured_sources()
        v2_uploads = [
            {
                "session_id": u["session_id"],
                "upload_id": u["upload_id"],
                "image_uri": u.get("raw_uri"),
                "uploaded_at": u["saved_at"].isoformat() if hasattr(u.get("saved_at"), "isoformat") else u.get("saved_at"),
                "confirmed_at": u["saved_at"].isoformat() if hasattr(u.get("saved_at"), "isoformat") else u.get("saved_at"),
                "extraction_status": "confirmed",
                "raw_extraction_payload": u.get("confirmed_payload"),
            }
            for u in upload_rows
        ]
        v2_orders = []
        v2_items = []
        v2_links = []
        seen_links = set()

        for row in order_rows_raw:
            mapped_order, mapped_items = map_v1_order_row_to_v2(row, sources=sources)
            upload_id_val = mapped_order.pop("upload_id")
            v2_orders.append(mapped_order)
            v2_items.extend(mapped_items)
            if upload_id_val:
                link_key = (mapped_order["session_id"], upload_id_val, mapped_order["order_id"])
                if link_key not in seen_links:
                    seen_links.add(link_key)
                    v2_links.append({
                        "session_id": mapped_order["session_id"],
                        "upload_id": upload_id_val,
                        "order_id": mapped_order["order_id"],
                        "linked_at": mapped_order["updated_at"],
                    })

        # Ensure upload_extractions contains any upload_id referenced by user_orders too.
        seen_uploads = {(u["session_id"], u["upload_id"]) for u in v2_uploads}
        for link in v2_links:
            if (link["session_id"], link["upload_id"]) not in seen_uploads:
                seen_uploads.add((link["session_id"], link["upload_id"]))
                v2_uploads.append({
                    "session_id": link["session_id"],
                    "upload_id": link["upload_id"],
                    "image_uri": None,
                    "uploaded_at": link["linked_at"],
                    "confirmed_at": link["linked_at"],
                    "extraction_status": "confirmed",
                    "raw_extraction_payload": None,
                })

        sql = f"""
        BEGIN TRANSACTION;

        MERGE {_qualified("upload_extractions", target_project, target_dataset)} T
        USING (
          SELECT
            JSON_VALUE(u, '$.session_id') AS session_id,
            JSON_VALUE(u, '$.upload_id') AS upload_id,
            JSON_VALUE(u, '$.image_uri') AS image_uri,
            COALESCE(SAFE_CAST(JSON_VALUE(u, '$.uploaded_at') AS TIMESTAMP), CURRENT_TIMESTAMP()) AS uploaded_at,
            SAFE_CAST(JSON_VALUE(u, '$.confirmed_at') AS TIMESTAMP) AS confirmed_at,
            JSON_VALUE(u, '$.extraction_status') AS extraction_status,
            JSON_VALUE(u, '$.raw_extraction_payload') AS raw_extraction_payload
          FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@uploads))) u
        ) S
        ON T.session_id = S.session_id AND T.upload_id = S.upload_id
        WHEN NOT MATCHED THEN INSERT (
          session_id, upload_id, image_uri, uploaded_at, confirmed_at,
          image_deleted_at, image_delete_status, extraction_status, raw_extraction_payload
        ) VALUES (
          S.session_id, S.upload_id, S.image_uri, S.uploaded_at, S.confirmed_at,
          NULL, NULL, S.extraction_status, S.raw_extraction_payload
        );

        MERGE {_qualified("fact_orders", target_project, target_dataset)} T
        USING (
          SELECT
            JSON_VALUE(o, '$.order_id') AS order_id,
            JSON_VALUE(o, '$.session_id') AS session_id,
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
            JSON_VALUE(o, '$.input_version') AS input_version,
            COALESCE(SAFE_CAST(JSON_VALUE(o, '$.updated_at') AS TIMESTAMP), CURRENT_TIMESTAMP()) AS updated_at
          FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@orders))) o
        ) S
        ON T.order_id = S.order_id
        WHEN NOT MATCHED THEN INSERT (
          order_id, session_id, restaurant_id, original_restaurant_text, provider,
          provider_reference, order_date, order_at, date_precision, order_date_text,
          currency, total_cents, input_version, updated_at
        ) VALUES (
          S.order_id, S.session_id, S.restaurant_id, S.original_restaurant_text, S.provider,
          S.provider_reference, S.order_date, S.order_at, S.date_precision, S.order_date_text,
          S.currency, S.total_cents, S.input_version, S.updated_at
        );

        MERGE {_qualified("upload_orders", target_project, target_dataset)} T
        USING (
          SELECT
            JSON_VALUE(l, '$.session_id') AS session_id,
            JSON_VALUE(l, '$.upload_id') AS upload_id,
            JSON_VALUE(l, '$.order_id') AS order_id,
            COALESCE(SAFE_CAST(JSON_VALUE(l, '$.linked_at') AS TIMESTAMP), CURRENT_TIMESTAMP()) AS linked_at
          FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@links))) l
        ) S
        ON T.session_id = S.session_id AND T.upload_id = S.upload_id AND T.order_id = S.order_id
        WHEN NOT MATCHED THEN INSERT (session_id, upload_id, order_id, linked_at)
        VALUES (S.session_id, S.upload_id, S.order_id, S.linked_at);

        MERGE {_qualified("fact_order_items", target_project, target_dataset)} T
        USING (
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
          FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@items))) it
        ) S
        ON T.line_id = S.line_id
        WHEN NOT MATCHED THEN INSERT (
          line_id, order_id, line_number, original_name, normalized_name, quantity,
          receipt_amount_cents, amount_basis, confirmed_unit_cents, confirmed_line_cents
        ) VALUES (
          S.line_id, S.order_id, S.line_number, S.original_name, S.normalized_name, S.quantity,
          S.receipt_amount_cents, S.amount_basis, S.confirmed_unit_cents, S.confirmed_line_cents
        );

        COMMIT TRANSACTION;
        """
        job = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("uploads", "STRING", json.dumps(v2_uploads)),
                bigquery.ScalarQueryParameter("orders", "STRING", json.dumps(v2_orders)),
                bigquery.ScalarQueryParameter("links", "STRING", json.dumps(v2_links)),
                bigquery.ScalarQueryParameter("items", "STRING", json.dumps(v2_items)),
            ],
            maximum_bytes_billed=MAX_BYTES_BILLED,
        )
        bq.query(sql, location=target_location, job_config=job).result(timeout=180)

    return {
        "migrated_uploads": len(v2_uploads),
        "migrated_orders": len(v2_orders),
        "migrated_links": len(v2_links),
        "migrated_items": len(v2_items),
    }


def reconcile_v1_to_v2(
    *,
    dataset: str | None = None,
    v1_receipts_dataset: str | None = None,
    project: str | None = None,
    location: str | None = None,
    client=None,
):
    """Run warehouse integrity & v1-vs-v2 reconciliation checks without mutating data."""
    target_dataset = settings.validate_identifier(dataset or settings.V2_DATASET, "dataset")
    src_receipts = settings.validate_identifier(v1_receipts_dataset or settings.RECEIPTS_DATASET, "dataset")
    target_project = settings.validate_project_id(project or settings.PROJECT)
    target_location = location or settings.LOCATION
    bq = client or get_client()

    curr_tbl = _qualified("current_menus", target_project, target_dataset)
    snap_tbl = _qualified("menu_snapshots", target_project, target_dataset)
    fact_tbl = _qualified("fact_menu_prices", target_project, target_dataset)
    mart_tbl = _qualified("mart_current_menu", target_project, target_dataset)
    exp_tbl = _qualified("snapshot_expiry_ledger", target_project, target_dataset)

    menu_check_sql = f"""
    SELECT
      (SELECT COUNT(*) FROM {curr_tbl}) AS published_sources,
      (SELECT COUNT(*) FROM {snap_tbl} WHERE status = 'approved') AS approved_snapshots,
      (SELECT COUNT(*) FROM {snap_tbl} WHERE status = 'failed') AS failed_snapshots,
      (
        SELECT COUNT(*)
        FROM {curr_tbl} cm
        LEFT JOIN {snap_tbl} s ON s.snapshot_id = cm.snapshot_id
        LEFT JOIN {exp_tbl} e ON e.snapshot_id = cm.snapshot_id
        WHERE s.snapshot_id IS NULL OR s.status != 'approved' OR e.snapshot_id IS NOT NULL
      ) AS bad_current_pointers,
      (
        SELECT COUNT(*)
        FROM {snap_tbl} s
        LEFT JOIN (
          SELECT snapshot_id, COUNT(*) AS n, COUNT(DISTINCT menu_item_id) AS u
          FROM {fact_tbl}
          GROUP BY snapshot_id
        ) p ON p.snapshot_id = s.snapshot_id
        WHERE s.status = 'approved'
          AND (COALESCE(p.n, 0) != COALESCE(s.staged_count, 0)
               OR COALESCE(p.n, 0) != COALESCE(s.final_count, 0)
               OR COALESCE(p.u, 0) != COALESCE(p.n, 0))
      ) AS bad_snapshot_counts,
      (
        SELECT COUNT(*)
        FROM {fact_tbl} f
        JOIN {snap_tbl} s ON s.snapshot_id = f.snapshot_id
        WHERE s.status = 'approved'
          AND (f.price_cents IS NULL OR f.price_cents < 0 OR f.currency != 'USD'
               OR f.price_kind NOT IN ('displayed', 'starting_price'))
      ) AS invalid_approved_prices,
      (SELECT COUNT(*) FROM {mart_tbl}) AS mart_current_rows
    """
    menu_stats = dict(list(bq.query(menu_check_sql, location=target_location).result(timeout=60))[0])

    receipt_check_sql = f"""
    SELECT
      (SELECT COUNT(*) FROM `{target_project}.{src_receipts}.user_orders`) AS v1_orders,
      (SELECT COALESCE(SUM(total_cents), 0) FROM `{target_project}.{src_receipts}.user_orders` WHERE currency = 'USD') AS v1_usd_total_cents,
      (SELECT COALESCE(SUM(ARRAY_LENGTH(JSON_QUERY_ARRAY(PARSE_JSON(items_json)))), 0) FROM `{target_project}.{src_receipts}.user_orders`) AS v1_items,
      (SELECT COUNT(*) FROM {_qualified("fact_orders", target_project, target_dataset)}) AS v2_orders,
      (SELECT COALESCE(SUM(total_cents), 0) FROM {_qualified("fact_orders", target_project, target_dataset)} WHERE currency = 'USD') AS v2_usd_total_cents,
      (SELECT COUNT(*) FROM {_qualified("fact_order_items", target_project, target_dataset)}) AS v2_items,
      (
        SELECT COUNT(*)
        FROM {_qualified("fact_orders", target_project, target_dataset)} o
        WHERE NOT EXISTS (
          SELECT 1 FROM {_qualified("upload_orders", target_project, target_dataset)} u
          WHERE u.session_id = o.session_id AND u.order_id = o.order_id
        )
      ) AS orphan_v2_orders
    """
    receipt_stats = dict(list(bq.query(receipt_check_sql, location=target_location).result(timeout=60))[0])

    menus_healthy = (
        menu_stats["bad_current_pointers"] == 0
        and menu_stats["bad_snapshot_counts"] == 0
        and menu_stats["invalid_approved_prices"] == 0
    )
    receipts_reconciled = (
        receipt_stats["v1_orders"] == receipt_stats["v2_orders"]
        and receipt_stats["v1_usd_total_cents"] == receipt_stats["v2_usd_total_cents"]
        and receipt_stats["v1_items"] == receipt_stats["v2_items"]
        and receipt_stats["orphan_v2_orders"] == 0
    )
    return {
        "dataset": target_dataset,
        "menus_healthy": menus_healthy,
        "receipts_reconciled": receipts_reconciled,
        "menus": menu_stats,
        "receipts": receipt_stats,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Stage 9 v2 backfill, dbt view/fact sync, receipt migration, and reconciliation.")
    ap.add_argument("--dataset", default=settings.V2_DATASET)
    ap.add_argument("--project", default=settings.PROJECT)
    ap.add_argument("--location", default=settings.LOCATION)
    ap.add_argument("--allow-nondev-dataset", action="store_true")
    ap.add_argument("--clear-synthetic", action="store_true", help="Remove Stage 1 synthetic test rows before real S3 backfill.")
    ap.add_argument("--backfill-sources", nargs="*", help="Source IDs to backfill from S3 (omit flag to skip backfill; pass with no values for all).")
    ap.add_argument("--sync-views", action="store_true", help="Create/refresh dbt-equivalent views and fact merges.")
    ap.add_argument("--migrate-receipts", action="store_true", help="Migrate v1 receipts into v2 tables without guessing unknowns.")
    ap.add_argument("--reconcile", action="store_true", help="Verify menu invariants and v1-to-v2 receipt parity.")
    args = ap.parse_args(argv)

    summary = {}
    if args.sync_views:
        ds = settings.validate_identifier(args.dataset, "dataset")
        if not args.allow_nondev_dataset:
            settings.assert_dev_isolated(ds)
        proj = settings.validate_project_id(args.project)
        bq = get_client()
        with warehouse_mutation_lock():
            ensure_v2_tables(bq, proj, ds, args.location, allow_nondev_dataset=args.allow_nondev_dataset)
            if args.clear_synthetic:
                clear_synthetic_seed(bq, proj, ds, args.location)
            sync_v2_views_and_facts(bq, proj, ds, args.location)
        summary["synced_views"] = True
    if args.backfill_sources is not None:
        summary["backfill"] = backfill_sources(
            args.backfill_sources or None,
            dataset=args.dataset,
            project=args.project,
            location=args.location,
            allow_nondev_dataset=args.allow_nondev_dataset,
            clear_synthetic=args.clear_synthetic and not args.sync_views,
        )
    if args.migrate_receipts:
        summary["receipt_migration"] = migrate_v1_receipts_to_v2(
            dataset=args.dataset,
            project=args.project,
            location=args.location,
            allow_nondev_dataset=args.allow_nondev_dataset,
        )
    if args.reconcile:
        summary["reconciliation"] = reconcile_v1_to_v2(
            dataset=args.dataset,
            project=args.project,
            location=args.location,
        )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
