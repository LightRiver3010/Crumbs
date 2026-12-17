"""Separate Airflow maintenance DAG for retention pruning and expired S3 cleanup."""
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys

from airflow import DAG
from airflow.models import Variable
from airflow.operators.python import PythonOperator

PROJECT_ROOT = Path(os.environ.get("DELIVERY_PROJECT_ROOT", str(Path(__file__).resolve().parent / "project")))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from shared.settings import V2_DATASET, validate_identifier

WAREHOUSE_POOL = os.environ.get("CRUMBS_WAREHOUSE_POOL", "crumbs_warehouse_mutation")
SECRET_VARS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")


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


def run_retention_cleanup(**context):
    """Execute retention pruning and S3 expiry after publication settles, serialized by the warehouse pool."""
    dataset = _target_dataset()
    subprocess.run(
        [
            os.environ.get("PYTHON_BIN", sys.executable),
            "-m",
            "menu_ingestion.retention",
            "--dataset",
            dataset,
        ],
        cwd=PROJECT_ROOT,
        check=True,
        env=_runtime_env(),
        timeout=900,
    )


with DAG(
    dag_id="delivery_menu_retention_cleanup",
    description="Daily retention pruning and S3 receipt/raw object expiry, isolated from ingestion status.",
    start_date=datetime(2026, 1, 1),
    schedule=os.environ.get("MENU_CLEANUP_SCHEDULE") or "30 1 * * *",
    catchup=False,
    is_paused_upon_creation=True,
    max_active_runs=1,
    dagrun_timeout=timedelta(minutes=30),
    default_args={
        "owner": "delivery-platform",
        "depends_on_past": False,
        "retries": 1,
        "retry_delay": timedelta(minutes=5),
    },
    tags=["retention", "maintenance", "bigquery", "s3"],
) as dag:
    cleanup_task = PythonOperator(
        task_id="prune_unprotected_snapshots_and_images",
        pool=WAREHOUSE_POOL,
        python_callable=run_retention_cleanup,
        execution_timeout=timedelta(minutes=20),
    )
