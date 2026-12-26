# Cloud Run Jobs + Workflows Migration Runbook

Runs Crumbs' v2 menu pipeline (`ingest` → `dbt build/test + publish` → `retention`) sequentially on one Cloud Scheduler cron trigger, replacing always-on Cloud Composer without touching the Streamlit web app or existing `airflow/` files during testing.

## 1. Artifact Registry (one-time)

Artifact Registry is GCP's private storage shelf for Docker images. Cloud Run Jobs pulls your container image from there whenever a job starts.

```powershell
# Enable required APIs (safe to re-run)
gcloud services enable `
  artifactregistry.googleapis.com `
  cloudbuild.googleapis.com `
  run.googleapis.com `
  workflows.googleapis.com `
  cloudscheduler.googleapis.com `
  --project=hackumass26

# Check if a repo already exists in us-east4
gcloud artifacts repositories list --project=hackumass26 --location=us-east4

# If not, create one dedicated to batch jobs
gcloud artifacts repositories create crumbs-jobs `
  --repository-format=docker `
  --location=us-east4 `
  --project=hackumass26 `
  --description="Crumbs batch ingestion/dbt/retention job images"
```

## 2. Stage, build, and push the job image

Root `.dockerignore` and `.gcloudignore` intentionally exclude `menu_ingestion/` and `dbt/` for the Streamlit app. `stage_build.ps1` stages only what the batch job needs into a clean folder and supplies job-specific ignore rules:

```powershell
$IMAGE = "us-east4-docker.pkg.dev/hackumass26/crumbs-jobs/crumbs-pipeline:v1"
.\jobs\stage_build.ps1 -OutputPath .\jobs-bundle -ImageUri $IMAGE -Submit
```

Remove `.\jobs-bundle` afterwards once the build succeeds (or pick a new `-OutputPath` next build).

## 3. Deploy the 3 Cloud Run Jobs (isolated to `crumbs_v2_dev`)

Use a service account with BigQuery access (`roles/bigquery.user` for `CREATE SCHEMA IF NOT EXISTS` preflight + dataset `WRITER` scoped to `crumbs_v2_dev`), Secret Manager accessor (`roles/secretmanager.secretAccessor`) on the required secrets, and no unneeded admin roles.

```powershell
$PROJECT = "hackumass26"
$REGION = "us-east4"
$IMAGE = "us-east4-docker.pkg.dev/hackumass26/crumbs-jobs/crumbs-pipeline:v1"
$SA = "crumbs-jobs-runner@hackumass26.iam.gserviceaccount.com" # create this SA first, or pick an existing one
$ENV = "CRUMBS_GCP_PROJECT=$PROJECT,CRUMBS_V2_DATASET=crumbs_v2_dev,DBT_TARGET=v2_dev,DBT_BIGQUERY_METHOD=oauth,AWS_USE_DEFAULT_CREDENTIALS=true,DELIVERY_ARTIFACTS_ROOT=/tmp/delivery-artifacts"
$SECRETS = "ZENROWS_API_KEY=zenrows_api_key:latest,AWS_ACCESS_KEY_ID=aws_access_key_id:latest,AWS_SECRET_ACCESS_KEY=aws_secret_access_key:latest"

# Job A: Parallel per-source scrape & stage (37 tasks, max 4 at a time; 0 retries avoids 3x ZenRows spend on deterministic validation failures)
gcloud run jobs create crumbs-menu-ingest `
  --project=$PROJECT --region=$REGION --image=$IMAGE --service-account=$SA `
  --cpu=1 --memory=1Gi --tasks=37 --parallelism=4 --max-retries=0 --task-timeout=16m `
  --set-env-vars=$ENV --set-secrets=$SECRETS `
  --args="ingest"

# Job B: Serialized dbt build/test + publish (1 container at a time replaces Airflow's 1-slot pool)
gcloud run jobs create crumbs-dbt-publish `
  --project=$PROJECT --region=$REGION --image=$IMAGE --service-account=$SA `
  --cpu=1 --memory=1Gi --tasks=1 --parallelism=1 --max-retries=1 --task-timeout=45m `
  --set-env-vars=$ENV --set-secrets=$SECRETS `
  --args="build-and-publish"

# Job C: Retention cleanup (runs after Job B inside the same Workflow; zero overlap)
gcloud run jobs create crumbs-retention-cleanup `
  --project=$PROJECT --region=$REGION --image=$IMAGE --service-account=$SA `
  --cpu=1 --memory=1Gi --tasks=1 --parallelism=1 --max-retries=1 --task-timeout=20m `
  --set-env-vars=$ENV --set-secrets=$SECRETS `
  --args="retention"
```

*(Secret names match `hackumass26` Secret Manager: `aws_access_key_id` and `aws_secret_access_key` already exist; create `zenrows_api_key` before running the commands above. If you use temporary AWS credentials, also add `AWS_SESSION_TOKEN=<secret_name>:latest` to `$SECRETS`.)*

## 4. Manual test ladder (before turning on the cron)

1. **Replay 1 saved S3 run (`$0` ZenRows):**
   ```powershell
   gcloud run jobs execute crumbs-menu-ingest --project=hackumass26 --region=us-east4 `
     --tasks=1 --args="ingest,--source,<SOURCE_ID>,--replay,<S3_RUN_UUID>" --wait
   gcloud run jobs execute crumbs-dbt-publish --project=hackumass26 --region=us-east4 --wait
   ```
2. **Test 1 live source (1 ZenRows credit):**
   ```powershell
   gcloud run jobs execute crumbs-menu-ingest --project=hackumass26 --region=us-east4 `
     --tasks=1 --args="ingest,--source,<SOURCE_ID>" --wait
   gcloud run jobs execute crumbs-dbt-publish --project=hackumass26 --region=us-east4 --wait
   ```
3. **Preview retention (no deletes):**
   ```powershell
   gcloud run jobs execute crumbs-retention-cleanup --project=hackumass26 --region=us-east4 `
     --args="retention,--dry-run" --wait
   ```
4. **Parity checks in BigQuery (`crumbs_v2_dev`):**
   - `menu_snapshots.staged_count == final_count == COUNT(*)` in `fact_menu_prices`.
   - Confirm Cloud Run logs show dbt actually executed `v2_snapshot_counts_reconcile` and `v2_snapshot_prices_valid` (not skipped!).
   - Confirm `current_menus` points only to `status = 'approved'` snapshots.
   - Re-run the same replay once more and verify row counts do not double.

## 5. Switch the clock (single Workflow + single Cloud Scheduler cron)

1. **Pause both Airflow DAGs first** and wait for any active run to finish:
   ```powershell
   gcloud composer environments run crumbs2 --project=hackumass26 --location=us-east4 dags pause -- delivery_menu_ingestion
   gcloud composer environments run crumbs2 --project=hackumass26 --location=us-east4 dags pause -- delivery_menu_retention_cleanup
   ```
2. **Deploy the Workflow:**
   ```powershell
   gcloud workflows deploy crumbs-menu-pipeline `
     --project=hackumass26 --location=us-east4 --source=jobs/workflow.yaml
   ```
3. **Create 1 Cloud Scheduler job** (using a minimal invoker SA with `roles/workflows.invoker`):
   ```powershell
   $bodyFile = Join-Path $env:TEMP "scheduler_body.json"
   [System.IO.File]::WriteAllText($bodyFile, '{"argument":"{}"}', (New-Object System.Text.UTF8Encoding($false)))
   gcloud scheduler jobs create http crumbs-menu-pipeline-daily `
     --project=hackumass26 --location=us-east4 `
     --schedule="0 0 * * *" --time-zone="America/New_York" `
     --uri="https://workflowexecutions.googleapis.com/v1/projects/hackumass26/locations/us-east4/workflows/crumbs-menu-pipeline/executions" `
     --http-method=POST `
     --headers="Content-Type=application/json" `
     --oauth-service-account-email="crumbs-scheduler@hackumass26.iam.gserviceaccount.com" `
     --message-body-from-file=$bodyFile
   Remove-Item -LiteralPath $bodyFile -Force -ErrorAction SilentlyContinue
   ```
4. **Add a Cloud Monitoring alert** on failed Cloud Workflow / Cloud Run Job executions.
5. **Soak 2–3 runs** while `crumbs2` stays paused as instant rollback (pause Scheduler, unpause Airflow).

## 6. Retire Cloud Composer & verify billing

Only after step 5 looks clean:
- Delete Composer environment `crumbs2` (`hackumass26`, `us-east4`).
- Delete leftover DAG GCS bucket `gs://us-east4-crumbs2-d5b9b70e-bucket/` once logs aren't needed.
- Leave BigQuery datasets, S3 bucket, Secret Manager secrets in use, and shared SA `vertex-express@...` alone.
- Wait 1–2 days and confirm **Cloud Composer = `$0/day`** in **GCP Billing → Reports**.
