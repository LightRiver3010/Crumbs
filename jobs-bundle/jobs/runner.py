"""Thin Cloud Run Jobs entrypoint replacing Crumbs' Airflow DAG conductor.

Subcommands:
  ingest             Scrape/stage one source selected by --source or CLOUD_RUN_TASK_INDEX.
  build-and-publish  Serialize dbt build/test + publication across staged snapshots.
  retention          Run retention pruning and expired S3 cleanup.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

from shared.bigquery import get_client
from shared.paths import ROOT
from shared.settings import (
    LOCATION,
    PROJECT,
    V2_DATASET,
    assert_dev_isolated,
    table_ref,
    validate_identifier,
    validate_project_id,
)

DEFAULT_CONFIG_PATH = ROOT / "config" / "sources.json"
DEFAULT_DBT_DIR = ROOT / "dbt"
DEFAULT_ARTIFACTS_ROOT = "/tmp/delivery-artifacts"
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_-]+")


def enabled_sources(config_path: Path = DEFAULT_CONFIG_PATH):
    """Return enabled source entries from config/sources.json in config order."""
    config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    sources = [
        source
        for source in config["sources"]
        if isinstance(source, dict) and source.get("enabled", True)
    ]
    if not sources:
        raise ValueError("No enabled menu sources configured.")
    return sources


def select_source_id(sources, *, explicit_source=None, task_index=None):
    """Pick one source ID from --source or Cloud Run's CLOUD_RUN_TASK_INDEX."""
    if explicit_source:
        if not any(s.get("id") == explicit_source for s in sources):
            raise ValueError(f"Source '{explicit_source}' is missing or disabled.")
        return explicit_source
    raw_index = task_index if task_index is not None else os.environ.get("CLOUD_RUN_TASK_INDEX")
    if raw_index is None or str(raw_index).strip() == "":
        raise ValueError("Pass --source or set CLOUD_RUN_TASK_INDEX.")
    try:
        idx = int(raw_index)
    except ValueError as exc:
        raise ValueError(f"Invalid CLOUD_RUN_TASK_INDEX: {raw_index!r}") from exc
    if idx < 0 or idx >= len(sources):
        raise ValueError(f"CLOUD_RUN_TASK_INDEX={idx} is out of range for {len(sources)} enabled sources.")
    return sources[idx]["id"]


def _resolve_dataset(dataset, *, allow_nondev=False):
    clean = validate_identifier(dataset or V2_DATASET, "dataset")
    return clean if allow_nondev else assert_dev_isolated(clean)


def _base_env(dataset):
    env = os.environ.copy()
    env.setdefault("AWS_USE_DEFAULT_CREDENTIALS", "true")
    env.setdefault("DELIVERY_ARTIFACTS_ROOT", DEFAULT_ARTIFACTS_ROOT)
    env["CRUMBS_V2_DATASET"] = dataset
    env["DBT_V2_DATASET"] = dataset
    env["DBT_BIGQUERY_DATASET"] = dataset
    return env


def _safe_token(value):
    return _SAFE_TOKEN_RE.sub("_", str(value)).strip("_") or "snapshot"


def build_ingest_command(
    source_id,
    dataset,
    *,
    batch_id=None,
    replay_run_id=None,
    allow_nondev=False,
    python_bin=None,
    config_path=DEFAULT_CONFIG_PATH,
):
    """Build the standalone menu_ingestion.ingest_menu CLI command for one source."""
    cmd = [
        python_bin or sys.executable,
        "-m",
        "menu_ingestion.ingest_menu",
        "--config",
        str(config_path),
        "--source",
        source_id,
        "--backend",
        "v2",
        "--dataset",
        dataset,
        "--stage-only",
    ]
    if replay_run_id:
        uuid.UUID(replay_run_id)
        cmd.extend(["--replay", replay_run_id])
    elif batch_id:
        cmd.extend(["--batch-id", batch_id])
    else:
        raise ValueError("Provide --batch-id / CLOUD_RUN_EXECUTION or --replay.")
    if allow_nondev:
        cmd.append("--allow-nondev-dataset")
    return cmd


def run_ingest(args, *, runner=subprocess.run):
    dataset = _resolve_dataset(args.dataset, allow_nondev=args.allow_nondev_dataset)
    sources = enabled_sources(args.config)
    source_id = select_source_id(sources, explicit_source=args.source)
    batch_id = None
    if not args.replay:
        batch_id = args.batch_id or os.environ.get("CLOUD_RUN_EXECUTION") or str(uuid.uuid4())
    cmd = build_ingest_command(
        source_id,
        dataset,
        batch_id=batch_id,
        replay_run_id=args.replay,
        allow_nondev=args.allow_nondev_dataset,
        config_path=args.config,
    )
    print(f"INGEST start | source={source_id} | dataset={dataset} | mode={'replay' if args.replay else 'live'}", flush=True)
    runner(cmd, cwd=ROOT, check=True, env=_base_env(dataset), timeout=900)
    print(f"INGEST ok | source={source_id}", flush=True)
    return 0


def list_staged_snapshots(client, project, dataset, location=LOCATION):
    """Return staged snapshot IDs ordered oldest-first (replaces Airflow XCom passing)."""
    proj = validate_project_id(project)
    ds = validate_identifier(dataset, "dataset")
    snap_table = table_ref("menu_snapshots", project=proj, dataset=ds, quoted=True)
    sql = f"""
        SELECT snapshot_id
        FROM {snap_table}
        WHERE status = 'staged'
        ORDER BY observed_at ASC, snapshot_id ASC
    """
    rows = client.query(sql, location=location).result(timeout=60)
    return [row.snapshot_id for row in rows]


def build_dbt_command(snapshot_id, dataset, *, dbt_target="v2_dev", dbt_dir=DEFAULT_DBT_DIR, attempt=1):
    """Build a snapshot-scoped dbt build command with isolated temp target and log directories."""
    safe_id = _safe_token(snapshot_id)
    tmp_root = Path(tempfile.gettempdir())
    target_dir = tmp_root / "delivery-dbt-target" / f"{safe_id}_try{attempt}"
    log_dir = tmp_root / "delivery-dbt-logs" / f"{safe_id}_try{attempt}"
    target_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    vars_dict = {"snapshot_id": snapshot_id, "v2_dataset": dataset, "enable_v2_models": True}
    vars_payload = json.dumps(vars_dict)
    return [
        "dbt",
        "build",
        "--project-dir",
        str(dbt_dir),
        "--profiles-dir",
        str(dbt_dir),
        "--target-path",
        str(target_dir),
        "--log-path",
        str(log_dir),
        "--target",
        dbt_target,
        "--select",
        "stg_v2_menu_candidates",
        "dim_menu_items",
        "fact_menu_prices",
        "mart_current_menu",
        "v2_snapshot_counts_reconcile",
        "v2_snapshot_prices_valid",
        "--vars",
        vars_payload,
    ]


def build_publish_command(
    snapshot_id,
    project,
    dataset,
    location,
    *,
    allow_nondev=False,
    replace_equal=False,
    python_bin=None,
):
    cmd = [
        python_bin or sys.executable,
        "-m",
        "menu_ingestion.publication",
        "--snapshot-id",
        snapshot_id,
        "--project",
        project,
        "--dataset",
        dataset,
        "--location",
        location,
        "--verify-table",
        "fact_menu_prices",
    ]
    if replace_equal:
        cmd.append("--replace-equal")
    if allow_nondev:
        cmd.append("--allow-nondev-dataset")
    return cmd


def run_build_and_publish(args, *, runner=subprocess.run, client_factory=get_client):
    project = validate_project_id(args.project)
    dataset = _resolve_dataset(args.dataset, allow_nondev=args.allow_nondev_dataset)
    if args.snapshot_id:
        snapshot_ids = list(args.snapshot_id)
    else:
        client = client_factory()
        snapshot_ids = list_staged_snapshots(client, project, dataset, location=args.location)

    if not snapshot_ids:
        print(json.dumps({"dataset": dataset, "processed": [], "status": "no_staged_snapshots"}))
        return 0

    env = _base_env(dataset)
    env["DBT_PROFILES_DIR"] = str(args.dbt_dir)
    env["DBT_PROJECT_DIR"] = str(args.dbt_dir)
    env["DBT_TARGET"] = args.dbt_target
    env["DBT_BIGQUERY_PROJECT"] = project
    env["DBT_BIGQUERY_LOCATION"] = args.location

    results = []
    for snapshot_id in snapshot_ids:
        print(f"BUILD_PUBLISH start | snapshot_id={snapshot_id} | dataset={dataset}", flush=True)
        try:
            dbt_cmd = build_dbt_command(
                snapshot_id,
                dataset,
                dbt_target=args.dbt_target,
                dbt_dir=args.dbt_dir,
            )
            runner(dbt_cmd, cwd=ROOT, check=True, env=env, timeout=600)
            pub_cmd = build_publish_command(
                snapshot_id,
                project,
                dataset,
                args.location,
                allow_nondev=args.allow_nondev_dataset,
                replace_equal=args.replace_equal,
            )
            runner(pub_cmd, cwd=ROOT, check=True, env=env, timeout=300)
            results.append({"snapshot_id": snapshot_id, "status": "published"})
            print(f"BUILD_PUBLISH ok | snapshot_id={snapshot_id}", flush=True)
        except Exception as exc:
            # Isolate per-snapshot failures so healthy menus still publish.
            print(f"BUILD_PUBLISH failed | snapshot_id={snapshot_id} | error={type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            results.append({"snapshot_id": snapshot_id, "status": "failed", "error": type(exc).__name__})

    summary = {"dataset": dataset, "processed": results}
    print(json.dumps(summary, indent=2), flush=True)
    return 1 if any(item["status"] == "failed" for item in results) else 0


def run_retention(args, *, runner=subprocess.run):
    project = validate_project_id(args.project)
    dataset = _resolve_dataset(args.dataset, allow_nondev=args.allow_nondev_dataset)
    cmd = [
        sys.executable,
        "-m",
        "menu_ingestion.retention",
        "--project",
        project,
        "--dataset",
        dataset,
        "--location",
        args.location,
    ]
    if args.dry_run:
        cmd.append("--dry-run")
    if args.allow_nondev_dataset:
        cmd.append("--allow-nondev-dataset")
    print(f"RETENTION start | dataset={dataset} | dry_run={args.dry_run}", flush=True)
    runner(cmd, cwd=ROOT, check=True, env=_base_env(dataset), timeout=900)
    print(f"RETENTION ok | dataset={dataset}", flush=True)
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Cloud Run Jobs runner for Crumbs v2 menu pipeline.")
    sub = ap.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser("ingest", help="Scrape/replay and stage one source.")
    ingest.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    ingest.add_argument("--source", default=None, help="Explicit source ID (otherwise CLOUD_RUN_TASK_INDEX).")
    ingest.add_argument("--batch-id", default=None, help="Override batch ID (otherwise CLOUD_RUN_EXECUTION).")
    ingest.add_argument("--replay", default=None, help="Replay an existing S3 run UUID without ZenRows.")
    ingest.add_argument("--dataset", default=V2_DATASET)
    ingest.add_argument("--allow-nondev-dataset", action="store_true")

    pub = sub.add_parser("build-and-publish", help="Run dbt build/test + publish sequentially for staged snapshots.")
    pub.add_argument("--snapshot-id", action="append", default=None, help="Explicit snapshot ID(s) to process.")
    pub.add_argument("--project", default=PROJECT)
    pub.add_argument("--dataset", default=V2_DATASET)
    pub.add_argument("--location", default=LOCATION)
    pub.add_argument("--dbt-dir", type=Path, default=DEFAULT_DBT_DIR)
    pub.add_argument("--dbt-target", default=os.environ.get("DBT_TARGET", "v2_dev"))
    pub.add_argument("--replace-equal", action="store_true")
    pub.add_argument("--allow-nondev-dataset", action="store_true")

    ret = sub.add_parser("retention", help="Run snapshot retention pruning and expired S3 cleanup.")
    ret.add_argument("--project", default=PROJECT)
    ret.add_argument("--dataset", default=V2_DATASET)
    ret.add_argument("--location", default=LOCATION)
    ret.add_argument("--dry-run", action="store_true")
    ret.add_argument("--allow-nondev-dataset", action="store_true")

    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "ingest":
        return run_ingest(args)
    if args.command == "build-and-publish":
        return run_build_and_publish(args)
    if args.command == "retention":
        return run_retention(args)
    raise ValueError(f"Unsupported command: {args.command}")


if __name__ == "__main__":
    sys.exit(main())
