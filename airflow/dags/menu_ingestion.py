"""Airflow orchestration for independent per-source menu capture, dbt validation, and publication."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys

from airflow import DAG
from airflow.models import Variable
from airflow.operators.bash import BashOperator
from airflow.operators.python import PythonOperator

PROJECT_ROOT = Path(os.environ.get("DELIVERY_PROJECT_ROOT", str(Path(__file__).resolve().parent / "project")))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from menu_ingestion.ingest_menu import source_run_id
from menu_ingestion.menu_parsers import TRANSFORM_VERSION, VERSIONS
from menu_ingestion.validation import deterministic_snapshot_id
from shared.settings import V2_DATASET, validate_identifier

CONFIG_PATH = PROJECT_ROOT / "config" / "sources.json"
WAREHOUSE_POOL = os.environ.get("CRUMBS_WAREHOUSE_POOL", "crumbs_warehouse_mutation")
SECRET_VARS = ("ZENROWS_API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")


def enabled_sources():
    """Return enabled source dicts from sources.json for independent chain generation."""
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    return [
        source
        for source in config["sources"]
        if isinstance(source, dict) and source.get("enabled", True)
    ]


def _target_dataset():
    value = os.environ.get("CRUMBS_V2_DATASET")
    if not value:
        try:
            value = Variable.get("CRUMBS_V2_DATASET", default_var=V2_DATASET)
        except Exception:
            value = V2_DATASET
    return validate_identifier(value, "dataset")


def _runtime_env():
    env = os.environ.copy()
    env["AWS_USE_DEFAULT_CREDENTIALS"] = "true"
    env["DELIVERY_ARTIFACTS_ROOT"] = "/tmp/delivery-artifacts"
    for name in SECRET_VARS:
        if name not in env:
            value = Variable.get(name, default_var=None)
            if value:
                env[name] = value
    return env


def run_source_stage(source_id, provider, **context):
    """Capture/replay and stage candidate rows for one source; push raw_run_id and snapshot_id."""
    dag_run = context["dag_run"]
    batch_id = dag_run.run_id
    raw_run_id = source_run_id(source_id, batch_id)
    snapshot_id = deterministic_snapshot_id(raw_run_id, VERSIONS[provider], TRANSFORM_VERSION)
    dataset = _target_dataset()

    subprocess.run(
        [
            os.environ.get("PYTHON_BIN", sys.executable),
            "-m",
            "menu_ingestion.ingest_menu",
            "--source",
            source_id,
            "--batch-id",
            batch_id,
            "--backend",
            "v2",
            "--dataset",
            dataset,
            "--stage-only",
        ],
        cwd=PROJECT_ROOT,
        check=True,
        env=_runtime_env(),
        timeout=900,
    )
    ti = context["ti"]
    ti.xcom_push(key="raw_run_id", value=raw_run_id)
    ti.xcom_push(key="snapshot_id", value=snapshot_id)
    ti.xcom_push(key="dataset", value=dataset)
    return {"source_id": source_id, "raw_run_id": raw_run_id, "snapshot_id": snapshot_id, "dataset": dataset}


def run_source_publish(source_id, ingest_task_id, **context):
    """Approve and publish one source's validated snapshot after dbt tests pass."""
    ti = context["ti"]
    snapshot_id = ti.xcom_pull(task_ids=ingest_task_id, key="snapshot_id")
    dataset = ti.xcom_pull(task_ids=ingest_task_id, key="dataset") or _target_dataset()
    if not snapshot_id:
        raise ValueError(f"Missing snapshot_id from {ingest_task_id}.")

    subprocess.run(
        [
            os.environ.get("PYTHON_BIN", sys.executable),
            "-m",
            "menu_ingestion.publication",
            "--snapshot-id",
            snapshot_id,
            "--dataset",
            dataset,
            "--verify-table",
            "fact_menu_prices",
        ],
        cwd=PROJECT_ROOT,
        check=True,
        env=_runtime_env(),
        timeout=300,
    )


def _dbt_build_command(safe_id, ingest_task_id):
    target_dir = f"/tmp/delivery-dbt-target/{safe_id}/{{{{ ts_nodash }}}}_try{{{{ task_instance.try_number }}}}"
    log_dir = f"/tmp/delivery-dbt-logs/{safe_id}/{{{{ ts_nodash }}}}_try{{{{ task_instance.try_number }}}}"
    snapshot_expr = f"{{{{ ti.xcom_pull(task_ids='{ingest_task_id}', key='snapshot_id') }}}}"
    dataset_expr = f"{{{{ ti.xcom_pull(task_ids='{ingest_task_id}', key='dataset') or '{_target_dataset()}' }}}}"
    vars_json = f'{{"snapshot_id": "{snapshot_expr}", "v2_dataset": "{dataset_expr}"}}'
    return (
        f"mkdir -p {target_dir} {log_dir} && "
        f"DBT_V2_DATASET={dataset_expr} DBT_BIGQUERY_DATASET={dataset_expr} "
        "dbt build "
        "--project-dir {{ params.dbt_dir }} "
        "--profiles-dir {{ params.dbt_dir }} "
        f"--target-path {target_dir} "
        f"--log-path {log_dir} "
        "--target {{ params.dbt_target }} "
        "--select stg_v2_menu_candidates dim_menu_items fact_menu_prices mart_current_menu "
        "v2_snapshot_counts_reconcile v2_snapshot_prices_valid "
        f"--vars '{vars_json}'"
    )


with DAG(
    dag_id="delivery_menu_ingestion",
    description="Independent per-source capture/stage -> dbt build/test -> publish chains.",
    start_date=datetime(2026, 1, 1),
    schedule=os.environ.get("MENU_INGESTION_SCHEDULE") or "@daily",
    catchup=False,
    is_paused_upon_creation=True,
    max_active_runs=1,
    max_active_tasks=4,
    dagrun_timeout=timedelta(minutes=60),
    default_args={
        "owner": "delivery-platform",
        "depends_on_past": False,
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
    },
    tags=["menus", "zenrows", "bigquery", "v2"],
) as dag:
    sources = enabled_sources()
    if not sources:
        raise ValueError("No enabled menu sources; refusing an empty ingestion DAG.")

    for source in sources:
        source_id = source["id"]
        provider = source["provider"]
        safe_id = source_id.replace("-", "_")
        ingest_task_id = f"ingest_{safe_id}"
        dbt_task_id = f"dbt_build_test_{safe_id}"
        publish_task_id = f"publish_{safe_id}"

        ingest_task = PythonOperator(
            task_id=ingest_task_id,
            python_callable=run_source_stage,
            op_kwargs={"source_id": source_id, "provider": provider},
            execution_timeout=timedelta(minutes=16),
        )
        dbt_task = BashOperator(
            task_id=dbt_task_id,
            pool=WAREHOUSE_POOL,
            bash_command=_dbt_build_command(safe_id, ingest_task_id),
            params={
                "dbt_dir": str(PROJECT_ROOT / "dbt"),
                "dbt_target": os.environ.get("DBT_TARGET", "v2_dev"),
            },
            append_env=True,
            env={
                "DBT_PROFILES_DIR": str(PROJECT_ROOT / "dbt"),
                "DBT_PROJECT_DIR": str(PROJECT_ROOT / "dbt"),
                "DBT_TARGET": os.environ.get("DBT_TARGET", "v2_dev"),
                "AWS_USE_DEFAULT_CREDENTIALS": "true",
                "DELIVERY_ARTIFACTS_ROOT": "/tmp/delivery-artifacts",
            },
            execution_timeout=timedelta(minutes=10),
        )
        publish_task = PythonOperator(
            task_id=publish_task_id,
            pool=WAREHOUSE_POOL,
            python_callable=run_source_publish,
            op_kwargs={"source_id": source_id, "ingest_task_id": ingest_task_id},
            execution_timeout=timedelta(minutes=6),
        )
        ingest_task >> dbt_task >> publish_task
