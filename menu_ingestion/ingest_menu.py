"""One bounded ZenRows fetch -> immutable S3 snapshot -> candidate staging -> validation -> publication.
Replay a saved run without fetching again: --replay RUN_ID.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qs, urlsplit
import uuid

from botocore.config import Config
from dotenv import load_dotenv
from google.cloud import bigquery
import requests

from menu_ingestion.menu_parsers import (
    COVERAGE,
    PARSERS,
    TRANSFORM_VERSION,
    VERSIONS,
    WAIT_FOR,
    parse_menu,
    store_id_from_url,
)
from menu_ingestion import publication
from menu_ingestion.validation import (
    deterministic_snapshot_id,
    raise_if_invalid,
    validate_candidate_snapshot,
)
from shared.aws import session
from shared.locks import warehouse_mutation_lock
from shared.paths import ARTIFACTS_ROOT, ROOT
from shared.settings import (
    BACKEND_VERSION,
    RAW_DATASET,
    V2_DATASET,
    assert_dev_isolated,
    render_sql,
    table_ref,
    validate_identifier,
    validate_project_id,
)


def manifest_store_id(manifest):
    # Read old immutable Uber Eats snapshots without requiring the legacy field in new config.
    return manifest.get("store_id", manifest.get("store_uuid"))


def now():
    return datetime.now(timezone.utc).isoformat()


def use_html_only(source):
    return source.get("html_only_tested") is True and source.get("html_only_matches_js") is True


def extract_snapshot(html, manifest, source):
    # Replay follows how this snapshot was fetched, even if source flags changed later.
    return PARSERS[source["provider"]](
        html,
        manifest_store_id(manifest),
        manifest.get("expected_heading", source.get("expected_heading")),
        html_only=manifest.get("fetch_options", {}).get("js_render", True) is False,
    )


def fetch_menu(url, api_key, provider, *, html_only=False):
    # One request; no automatic paid escalation, including when HTML extraction fails.
    params = {
        "url": url,
        "apikey": api_key,
        "js_render": "false" if html_only else "true",
        "premium_proxy": "false",
    }
    if not html_only:
        params["wait_for"] = WAIT_FOR[provider]
    try:
        response = requests.get("https://api.zenrows.com/v1/", params=params, timeout=(15, 120))
    except requests.RequestException:
        # Requests exceptions can contain the API key in the URL.
        raise RuntimeError("ZenRows transport failure; request URL suppressed to protect the key.") from None
    if response.status_code != 200:
        raise RuntimeError(f"ZenRows returned HTTP {response.status_code}; response suppressed to protect credentials.")
    return response.content, {
        "http_status": response.status_code,
        "credit_cost": response.headers.get("X-Request-Cost"),
        "fetch_options": {"js_render": not html_only, "premium_proxy": False},
    }


def read_s3(s3, bucket, key):
    output = io.BytesIO()
    s3.download_fileobj(bucket, key, output)
    return output.getvalue()


def put_json(s3, bucket, key, value, immutable=False):
    args = {
        "Bucket": bucket,
        "Key": key,
        "Body": json.dumps(value, indent=2).encode(),
        "ContentType": "application/json",
    }
    if immutable:
        args["IfNoneMatch"] = "*"
    s3.put_object(**args)


def merge_rows(client, project, location, name, rows, key, *, dataset=RAW_DATASET, update_on_match=None):
    """Parameterize destination dataset cleanly across v1 and v2 tables."""
    return publication.merge_rows(
        client,
        project,
        location,
        name,
        rows,
        key,
        dataset=dataset,
        update_on_match=update_on_match,
    )


def capture_snapshot(cfg, args, run_id, s3, folder, prefix):
    """Capture a fresh menu snapshot or reload an immutable S3/local capture without mutating observed_at."""
    raw_key, manifest_key = f"{prefix}/response.html", f"{prefix}/manifest.json"
    if args.batch_id and not args.fetch_only:
        # A retry of the same Airflow run reuses the prior immutable snapshot.
        try:
            read_s3(s3, cfg["bucket"], manifest_key)
            args.replay = run_id
        except s3.exceptions.ClientError as exc:
            if exc.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
                raise
            if (folder / "manifest.json").exists():
                args.resume_local = run_id

    if args.replay:
        manifest = json.loads(read_s3(s3, cfg["bucket"], manifest_key))
        if manifest["run_id"] != run_id:
            raise ValueError("Replay manifest run ID mismatch.")
    elif args.resume_local:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        html_bytes = (folder / "response.html").read_bytes()
        if manifest["run_id"] != run_id or hashlib.sha256(html_bytes).hexdigest() != manifest["sha256"]:
            raise ValueError("Local snapshot integrity check failed.")
        if manifest_store_id(manifest) != cfg["store_id"] or manifest["raw_uri"] != f's3://{cfg["bucket"]}/{raw_key}':
            raise ValueError("Local snapshot belongs to a different source or destination.")
        for key, content, mime in (
            (raw_key, html_bytes, "text/html; charset=utf-8"),
            (manifest_key, json.dumps(manifest, indent=2).encode(), "application/json"),
        ):
            try:
                s3.put_object(Bucket=cfg["bucket"], Key=key, Body=content, ContentType=mime, IfNoneMatch="*")
            except s3.exceptions.ClientError as exc:
                if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
                    raise
                if read_s3(s3, cfg["bucket"], key) != content:
                    raise ValueError("Existing S3 snapshot differs; refusing overwrite.") from exc
        print("PASS: Saved local response persisted to S3.", flush=True)
    else:
        if not os.getenv("ZENROWS_API_KEY"):
            raise ValueError("ZENROWS_API_KEY is missing from the project .env.")
        print(f"Run ID: {run_id}", flush=True)
        started = now()
        html_bytes, fetch_metadata = fetch_menu(
            cfg["url"],
            os.environ["ZENROWS_API_KEY"],
            cfg["provider"],
            html_only=use_html_only(cfg),
        )
        (folder / "response.html").write_bytes(html_bytes)
        manifest = {
            "run_id": run_id,
            "requested_at": started,
            "observed_at": now(),
            "source_url": cfg["url"],
            "store_id": cfg["store_id"],
            "source_id": cfg["id"],
            "restaurant_id": cfg.get("restaurant_id"),
            "provider": cfg["provider"],
            "expected_heading": cfg.get("expected_heading"),
            "currency": cfg["currency"],
            "fulfillment_mode": cfg["fulfillment_mode"],
            "destination_context": "URL-supplied context; not independently verified",
            "raw_uri": f's3://{cfg["bucket"]}/{raw_key}',
            "sha256": hashlib.sha256(html_bytes).hexdigest(),
            "coverage": (
                "Embedded menu records; full menu coverage is a project assumption, not verified"
                if use_html_only(cfg)
                else COVERAGE[cfg["provider"]]
            ),
            **fetch_metadata,
        }
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if not args.fetch_only:
            s3.put_object(
                Bucket=cfg["bucket"],
                Key=raw_key,
                Body=html_bytes,
                ContentType="text/html; charset=utf-8",
                IfNoneMatch="*",
            )
            put_json(s3, cfg["bucket"], manifest_key, manifest, immutable=True)
            print("PASS: Original response saved to S3.", flush=True)

    if not args.fetch_only:
        html_bytes = read_s3(s3, cfg["bucket"], raw_key)
        if hashlib.sha256(html_bytes).hexdigest() != manifest["sha256"]:
            raise ValueError("S3 snapshot hash mismatch.")
        (folder / "response.html").write_bytes(html_bytes)
    return manifest, html_bytes


def _target_dataset(args):
    backend = (getattr(args, "backend", None) or BACKEND_VERSION).strip().lower()
    if backend == "v2":
        dataset = validate_identifier(getattr(args, "dataset", None) or V2_DATASET, "dataset")
        if not getattr(args, "allow_nondev_dataset", False):
            assert_dev_isolated(dataset)
        return "v2", dataset
    dataset = validate_identifier(getattr(args, "dataset", None) or RAW_DATASET, "dataset")
    return "v1", dataset


def _run_v2_pipeline(cfg, args, run_id, manifest, html_bytes, parser_version, s3, client, folder, prefix, dataset):
    """Parse, validate, stage candidates, and optionally approve/publish into the v2 dataset."""
    snapshot_id = deterministic_snapshot_id(run_id, parser_version, TRANSFORM_VERSION)
    report_artifact_path = folder / "extracted.json"
    items, rejects, card_count = extract_snapshot(html_bytes, manifest, cfg)
    validation_report = validate_candidate_snapshot(manifest, cfg, items, rejects, card_count)
    report = {
        "parser_version": parser_version,
        "transform_version": TRANSFORM_VERSION,
        "run_id": run_id,
        "snapshot_id": snapshot_id,
        "card_count": card_count,
        "item_count": len(items),
        "rejects": rejects,
        "validation": validation_report,
        "coverage": manifest["coverage"],
        "items": items,
    }
    report_artifact_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(
        f"PASS: {len(items)} unique items extracted; "
        f"{validation_report['excluded_option_count']} option skips; "
        f"{validation_report['failed_listing_count']} failed listings.",
        flush=True,
    )
    if args.fetch_only:
        print(f"LOCAL ONLY: {folder}. No S3 or BigQuery writes.")
        return snapshot_id

    extracted_uri = f"s3://{cfg['bucket']}/{prefix}/{parser_version}/extracted.json"
    put_json(s3, cfg["bucket"], f"{prefix}/{parser_version}/extracted.json", report)

    with warehouse_mutation_lock():
        if not validation_report["passed"]:
            failed_header = publication.build_snapshot_header(
                snapshot_id,
                run_id,
                manifest,
                cfg,
                parser_version,
                TRANSFORM_VERSION,
                validation_report,
                status="failed",
            )
            publication.stage_candidate_snapshot(client, cfg["project"], dataset, cfg["location"], failed_header, [])
            publication.mark_snapshot_failed(client, cfg["project"], dataset, cfg["location"], snapshot_id, validation_report)
            raise_if_invalid(validation_report)

        publication.upsert_restaurant(client, cfg["project"], dataset, cfg["location"], cfg)
        header = publication.build_snapshot_header(
            snapshot_id,
            run_id,
            manifest,
            cfg,
            parser_version,
            TRANSFORM_VERSION,
            validation_report,
            status="staged",
        )
        candidate_rows = publication.build_candidate_rows(snapshot_id, manifest, cfg, items)
        stage_result = publication.stage_candidate_snapshot(
            client,
            cfg["project"],
            dataset,
            cfg["location"],
            header,
            candidate_rows,
        )
        publication.record_ingestion_attempt(
            client,
            cfg["project"],
            dataset,
            cfg["location"],
            raw_run_id=run_id,
            snapshot_id=snapshot_id,
            source_id=cfg["id"],
            stage="stage",
            status="success",
            diagnostics_uri=extracted_uri,
            attempted_at=manifest.get("requested_at"),
        )
        print(f"STAGED: {stage_result['staged_count']} candidates in {cfg['project']}.{dataset}.menu_price_candidates (snapshot {snapshot_id})")

        if not getattr(args, "stage_only", False):
            publication.approve_and_publish_snapshot(
                client,
                cfg["project"],
                dataset,
                cfg["location"],
                snapshot_id,
                replace_equal=getattr(args, "replace_equal", False),
                verify_table=getattr(args, "verify_table", "menu_price_candidates"),
            )
            publication.record_ingestion_attempt(
                client,
                cfg["project"],
                dataset,
                cfg["location"],
                raw_run_id=run_id,
                snapshot_id=snapshot_id,
                source_id=cfg["id"],
                stage="publish",
                status="success",
                diagnostics_uri=extracted_uri,
                attempted_at=manifest.get("requested_at"),
            )
            print(f"PUBLISHED: snapshot {snapshot_id} approved in {cfg['project']}.{dataset}")
    return snapshot_id


def run_source(cfg, args, run_id):
    """Run a single source. Return nonzero on failure so an orchestrator can retry."""
    parser_version = VERSIONS[cfg["provider"]]
    folder = ARTIFACTS_ROOT / run_id
    folder.mkdir(parents=True, exist_ok=True)
    prefix = f"raw/menus/{cfg['provider']}/{cfg['id']}/{run_id}"
    s3 = client = manifest = None
    backend, dataset = _target_dataset(args)
    stage = "preflight"
    snapshot_id = deterministic_snapshot_id(run_id, parser_version, TRANSFORM_VERSION) if backend == "v2" else None
    try:
        if sum(bool(x) for x in (args.fetch_only, args.replay, args.resume_local)) > 1:
            raise ValueError("Choose only one of --fetch-only, --replay, --resume-local.")
        if not args.fetch_only:
            aws_session = session(cfg["region"], cfg.get("profile"))
            s3 = aws_session.client(
                "s3",
                config=Config(
                    connect_timeout=10,
                    read_timeout=30,
                    retries={"total_max_attempts": 3, "mode": "standard"},
                ),
            )
            s3.head_bucket(Bucket=cfg["bucket"])
            client = bigquery.Client(project=cfg["project"])
            if backend == "v2":
                ddl = render_sql(
                    ROOT / "sql/setup_v2_tables.sql",
                    project=cfg["project"],
                    dataset=dataset,
                    location=cfg["location"],
                    dev_only=not getattr(args, "allow_nondev_dataset", False),
                )
                client.query(ddl, location=cfg["location"]).result(timeout=120)
            else:
                ds_obj = client.get_dataset(f'{cfg["project"]}.{dataset}')
                if ds_obj.location.lower() != cfg["location"].lower():
                    raise ValueError(f"Expected dataset location {cfg['location']}, got {ds_obj.location}.")
                client.query(
                    (ROOT / "sql/setup_raw_tables.sql").read_text(encoding="utf-8-sig"),
                    location=cfg["location"],
                ).result(timeout=120)

        stage = "capture or replay snapshot"
        manifest, html_bytes = capture_snapshot(cfg, args, run_id, s3, folder, prefix)

        stage = "extract and validate menu cards"
        if backend == "v2":
            _run_v2_pipeline(cfg, args, run_id, manifest, html_bytes, parser_version, s3, client, folder, prefix, dataset)
            return 0

        if manifest_store_id(manifest) != cfg["store_id"] or manifest.get("source_id", cfg["id"]) != cfg["id"]:
            raise ValueError("Snapshot belongs to a different source.")
        items, rejects, card_count = extract_snapshot(html_bytes, manifest, cfg)
        validation_report = validate_candidate_snapshot(manifest, cfg, items, rejects, card_count)
        rows = [
            {
                "observation_id": hashlib.sha256(f'{run_id}|{x["source_item_id"]}'.encode()).hexdigest(),
                "run_id": run_id,
                "branch_id": manifest_store_id(manifest),
                "provider": cfg["provider"],
                "source_item_id": x["source_item_id"],
                "item_name": x["item_name"],
                "variant": x.get("variant"),
                "price_cents": x["price_cents"],
                "currency": manifest["currency"],
                "fulfillment_mode": manifest["fulfillment_mode"],
                "observed_at": manifest["observed_at"],
                "source_url": manifest["source_url"],
                "raw_uri": manifest["raw_uri"],
            }
            for x in items
        ]
        report = {
            "parser_version": parser_version,
            "run_id": run_id,
            "card_count": card_count,
            "item_count": len(items),
            "rejects": rejects,
            "validation": validation_report,
            "coverage": manifest["coverage"],
            "items": items,
        }
        (folder / "extracted.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(
            f"PASS: {len(items)} unique items extracted; "
            f"{validation_report['excluded_option_count']} option skips; "
            f"{validation_report['failed_listing_count']} failed listings.",
            flush=True,
        )
        if args.fetch_only:
            print(f"LOCAL ONLY: {folder}. No S3 or BigQuery writes.")
            return 0
        put_json(s3, cfg["bucket"], f"{prefix}/{parser_version}/extracted.json", report)
        raise_if_invalid(validation_report)

        stage = "load BigQuery observations"
        merge_rows(client, cfg["project"], cfg["location"], "menu_observations", rows, "observation_id", dataset=dataset)
        stage = "record successful ingestion run"
        run_record = {
            "run_id": run_id,
            "source": cfg["provider"],
            "requested_at": manifest["requested_at"],
            "finished_at": now(),
            "status": "success_partial_coverage",
            "raw_uri": manifest["raw_uri"],
            "row_count": len(rows),
            "error_message": None,
        }
        merge_rows(client, cfg["project"], cfg["location"], "ingestion_runs", [run_record], "run_id", dataset=dataset)
        obs_table = table_ref("menu_observations", dataset=dataset, project=cfg["project"])
        result = list(
            client.query(
                f"SELECT COUNT(*) AS n, COUNT(DISTINCT observation_id) AS unique_n FROM {obs_table} WHERE run_id=@run",
                location=cfg["location"],
                job_config=bigquery.QueryJobConfig(
                    maximum_bytes_billed=100 * 1024**2,
                    query_parameters=[bigquery.ScalarQueryParameter("run", "STRING", run_id)],
                ),
            ).result(timeout=120)
        )[0]
        if result.n != len(rows) or result.unique_n != len(rows):
            raise ValueError("Warehouse count/deduplication verification failed.")
        print(f"SUCCESS: {result.n} verified observations in {cfg['project']}.{dataset}.menu_observations")
        print(f"Coverage: {manifest['coverage']}")
        print(f"Replay without fetching: python -m menu_ingestion.ingest_menu --source {cfg['id']} --replay {run_id}")
        return 0
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        secret = os.getenv("ZENROWS_API_KEY")
        if secret:
            message = message.replace(secret, "[REDACTED]")
        failure = {
            "source_id": cfg["id"],
            "run_id": run_id,
            "snapshot_id": snapshot_id,
            "stage": stage,
            "error": message,
            "finished_at": now(),
        }
        (folder / "failure.json").write_text(json.dumps(failure, indent=2), encoding="utf-8")
        if s3 and manifest:
            try:
                put_json(s3, cfg["bucket"], f"{prefix}/failure.json", failure)
                if client:
                    if backend == "v2":
                        publication.record_ingestion_attempt(
                            client,
                            cfg["project"],
                            dataset,
                            cfg["location"],
                            raw_run_id=run_id,
                            snapshot_id=snapshot_id,
                            source_id=cfg["id"],
                            stage=stage,
                            status="failed",
                            error_message=f"Failed during {stage}: {message}",
                            diagnostics_uri=f"s3://{cfg['bucket']}/{prefix}/failure.json",
                            attempted_at=manifest.get("requested_at"),
                        )
                    else:
                        merge_rows(
                            client,
                            cfg["project"],
                            cfg["location"],
                            "ingestion_runs",
                            [{
                                "run_id": run_id,
                                "source": cfg["provider"],
                                "requested_at": manifest["requested_at"],
                                "finished_at": now(),
                                "status": "failed",
                                "raw_uri": manifest["raw_uri"],
                                "row_count": None,
                                "error_message": f"Failed during {stage}; see S3 failure manifest.",
                            }],
                            "run_id",
                            dataset=dataset,
                        )
            except Exception:
                print("Could not persist failure status to cloud; local failure.json retained.", file=sys.stderr)
        print(f"FAIL during {stage}: {message}", file=sys.stderr)
        print(f"Local diagnostic folder: {folder}", file=sys.stderr)
        return 1


def load_sources(path):
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    defaults = config.get("defaults", {})
    sources, ids, active_contexts = [], set(), set()
    for entry in config["sources"]:
        source = {**defaults, **entry}
        # Proof belongs to each individual source, never inherited from shared defaults.
        for flag in ("html_only_tested", "html_only_matches_js"):
            source[flag] = entry.get(flag, False)
            if type(source[flag]) is not bool:
                raise ValueError(f"{entry.get('id', 'source')}: {flag} must be true or false.")

        source_id = source.get("id", "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", source_id) or source_id in ids:
            raise ValueError("Each source needs a unique lowercase id using letters, numbers, - or _.")
        ids.add(source_id)
        if not isinstance(source.get("enabled", True), bool):
            raise ValueError(f"{source_id}: enabled must be true or false.")
        if not source.get("enabled", True):
            continue
        restaurant_id = source.get("restaurant_id", "")
        if not isinstance(restaurant_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", restaurant_id):
            raise ValueError(f"{source_id}: restaurant_id must be a non-empty lowercase slug.")
        if source.get("provider") not in PARSERS:
            raise ValueError(f"{source_id}: unsupported provider; add and test a parser first.")
        parsed = urlsplit(source.get("url", ""))
        provider = source["provider"]
        host = {"ubereats": "www.ubereats.com", "doordash": "www.doordash.com"}[provider]
        if parsed.scheme != "https" or parsed.hostname != host or not parsed.path.startswith("/store/"):
            raise ValueError(f"{source_id}: expected an HTTPS {provider} store URL.")
        store_id = source.get("store_id")
        if not isinstance(store_id, str) or not store_id.strip():
            raise ValueError(f"{source_id}: store_id must be a nonempty string.")
        if provider == "doordash" and store_id_from_url(source["url"]) != store_id:
            raise ValueError(f"{source_id}: store_id does not match the DoorDash URL.")
        if source.get("currency") != "USD":
            raise ValueError(f"{source_id}: this parser currently supports USD prices only.")
        if source.get("fulfillment_mode") not in ("DELIVERY", "PICKUP"):
            raise ValueError(f"{source_id}: fulfillment_mode must be DELIVERY or PICKUP.")
        query = parse_qs(parsed.query)
        if provider == "ubereats":
            mode = query.get("diningMode", [None])[0]
        else:
            # DoorDash store URLs omit `pickup` for the default delivery mode.
            mode = {"true": "PICKUP", "false": "DELIVERY"}.get(query.get("pickup", ["false"])[0])
        if mode != source["fulfillment_mode"]:
            raise ValueError(f"{source_id}: URL diningMode must match fulfillment_mode.")
        active_key = (restaurant_id, provider, source["fulfillment_mode"])
        if active_key in active_contexts:
            raise ValueError(
                f"{source_id}: duplicate active source for ({restaurant_id}, {provider}, {source['fulfillment_mode']})."
            )
        active_contexts.add(active_key)
        for field in ("bucket", "project", "region", "location"):
            if not source.get(field):
                raise ValueError(f"{source_id}: missing {field}.")
        validate_project_id(source["project"])
        sources.append(source)
    if not sources:
        raise ValueError("No enabled sources configured.")
    return sources


def source_run_id(source_id, batch_id):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"delivery-menu|{batch_id}|{source_id}"))


def run_batch(sources, args, runner=run_source):
    results = []
    batch_id = args.batch_id or str(uuid.uuid4())
    for source in sources:
        run_id = (
            str(uuid.UUID(args.replay or args.resume_local))
            if (args.replay or args.resume_local)
            else source_run_id(source["id"], batch_id)
        )
        per_source_args = argparse.Namespace(**vars(args))
        print(f"Source: {source['id']} | run: {run_id}", flush=True)
        # The runner handles ordinary failures; protect remaining sources from unexpected errors.
        try:
            code = runner(source, per_source_args, run_id)
        except Exception as exc:
            print(f"Source {source['id']} failed unexpectedly ({type(exc).__name__}).", file=sys.stderr)
            code = 1
        results.append({"source_id": source["id"], "run_id": run_id, "status": "success" if code == 0 else "failed"})
    summary = {"batch_id": batch_id, "sources": results}
    folder = ARTIFACTS_ROOT / "batches"
    folder.mkdir(parents=True, exist_ok=True)
    summary_path = folder / (hashlib.sha256(batch_id.encode()).hexdigest() + ".json")
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 1 if any(x["status"] == "failed" for x in results) else 0


def main():
    ap = argparse.ArgumentParser(description="Process every enabled menu source, or select one for Airflow.")
    ap.add_argument("--config", type=Path, default=ROOT / "config/sources.json")
    ap.add_argument("--source", help="Process only this source ID; recommended for one Airflow task per source.")
    ap.add_argument("--batch-id", help="Stable Airflow run ID; reuse on retries to prevent duplicate observations.")
    ap.add_argument("--backend", choices=("v1", "v2"), default=None, help="Override configured backend version.")
    ap.add_argument("--dataset", default=None, help="Target BigQuery dataset override.")
    ap.add_argument("--stage-only", action="store_true", help="Stage candidates in v2 without approving/publishing.")
    ap.add_argument("--replace-equal", action="store_true", help="Allow equal observed_at revision to replace current pointer.")
    ap.add_argument("--allow-nondev-dataset", action="store_true", help="Allow v2 writes outside dev datasets.")
    actions = ap.add_mutually_exclusive_group()
    actions.add_argument("--replay")
    actions.add_argument("--resume-local")
    actions.add_argument("--fetch-only", action="store_true")
    ap.add_argument("--list-sources", action="store_true", help="Validate configuration and print IDs without cloud calls.")
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    try:
        sources = load_sources(args.config)
        if args.source:
            sources = [s for s in sources if s["id"] == args.source]
            if not sources:
                raise ValueError("Selected source is missing or disabled.")
        if args.list_sources:
            print("\n".join(s["id"] for s in sources))
            return 0
        if (args.replay or args.resume_local) and len(sources) != 1:
            raise ValueError("Use --source when replaying a run in a multi-source configuration.")
        if args.batch_id and (args.replay or args.resume_local or args.fetch_only):
            raise ValueError("--batch-id is only for normal cloud runs.")
        if args.replay or args.resume_local:
            uuid.UUID(args.replay or args.resume_local)
        return run_batch(sources, args)
    except (ValueError, KeyError, OSError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
