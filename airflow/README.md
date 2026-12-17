# Airflow menu ingestion

`dags/menu_ingestion.py` creates one independent publication chain per enabled source in
`config/sources.json`:

```text
ingest_<source> -> dbt_build_test_<source> (pool=1) -> publish_<source> (pool=1)
```

Each chain passes deterministic `raw_run_id` and `snapshot_id` values via XCom. Parallel
`dbt build` invocations isolate their own `--target-path` and `--log-path` directories
per source/attempt and serialize BigQuery mutations through a 1-slot Airflow pool
(`crumbs_warehouse_mutation`, overridable via `CRUMBS_WAREHOUSE_POOL`). No shared
`all_done` leaf task sits at the end—each `publish_<source>` task is its own leaf so
healthy sources still publish when one source fails, while the DAG run visibly reports
failure.

Create the 1-slot pool once in Cloud Composer before unpausing:

```powershell
gcloud composer environments run crumbs2 `
  --project hackumass26 --location us-east4 pools set -- crumbs_warehouse_mutation 1 "Serialize dbt and BigQuery publication/retention mutations"
```

Retention pruning and S3 expiry run separately in `dags/menu_retention_cleanup.py`
(`delivery_menu_retention_cleanup`, daily at `01:30 UTC` via `MENU_CLEANUP_SCHEDULE`)
sharing the same 1-slot `crumbs_warehouse_mutation` pool so cleanup never races with
publication and a cleanup failure never revokes an approved snapshot.

Both DAGs are paused when first discovered so dependencies, pools, and credentials can
be verified before paid scraping starts. Existing Airflow installations preserve the
current pause state, so unpause once after uploading or updating the DAGs:

```powershell
gcloud composer environments run crumbs2 `
  --project hackumass26 --location us-east4 dags unpause -- delivery_menu_ingestion
```

An Airflow web server being reachable does not mean the scheduler is running
or that this DAG is enabled. Confirm that the DAG has a recent scheduled run
and that the scheduler is healthy before diagnosing ZenRows.

For post-demo twice-daily operation, set
`MENU_INGESTION_SCHEDULE=0 0,12 * * *` (UTC) in the Airflow worker
environment.

Required Airflow environment:

- `DELIVERY_PROJECT_ROOT`: repository path visible to the worker
- `PYTHON_BIN`: Python executable with repository dependencies installed
- `CRUMBS_V2_DATASET`: isolated v2 BigQuery dataset (defaults to `crumbs_v2_dev`)
- `DBT_TARGET`: dbt target profile (`v2_dev` for isolated v2 runs)
- `ZENROWS_API_KEY`: Airflow connection/secret-backed environment variable
- AWS credentials for the configured S3 bucket
- Google credentials for BigQuery and dbt

The DAG does not treat an unchanged menu as an error. S3 retains every
immutable raw snapshot; failed scrapes log separately to `ingestion_attempts`
without revoking prior approved snapshots; and manual CLI replays use the shared
process lock (`shared/locks.py`) so they do not race scheduled publications.

## Cloud Composer

For managed Airflow on Google Cloud, use the Composer deployment bundle in
[airflow/composer/README.md](composer/README.md). `stage.ps1` packages all DAG files
under `airflow/dags/*.py` together with `menu_ingestion/`, `menu_comparison/`,
`receipt_extraction/`, `shared/`, `config/`, `sql/`, `tests/`, and `dbt/` (including
`models/`, `tests/`, `macros/`, and `seeds/`) under the Composer DAG bucket. The
Composer environment must set `DELIVERY_PROJECT_ROOT=/home/airflow/gcs/dags/project`
and provide ZenRows/AWS secrets through its secret-management integration. The Composer
service account supplies Google Application Default Credentials for BigQuery and dbt.
