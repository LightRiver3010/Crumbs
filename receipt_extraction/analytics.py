"""Summaries only for the current anonymous session; currencies stay separate."""
from google.cloud import bigquery
from shared.bigquery import get_client
from shared.paths import ROOT
import shared.settings as settings


def summarize(session_id, *, backend_version=None, dataset=None, project=None, client=None):
    version = (
        backend_version.strip().lower()
        if backend_version is not None
        else ("v2" if dataset is not None and dataset != settings.RECEIPTS_DATASET else settings.BACKEND_VERSION)
    )
    if version == "v2":
        sql = settings.render_sql(
            ROOT / "sql/receipt_summary_v2.sql",
            project=project,
            dataset=dataset or settings.V2_DATASET,
        )
    else:
        proj = settings.validate_project_id(project or settings.PROJECT)
        sql = (ROOT / "sql/receipt_summary.sql").read_text(encoding="utf-8").replace("{project}", proj)
    config = bigquery.QueryJobConfig(query_parameters=[bigquery.ScalarQueryParameter("session", "STRING", session_id)])
    return [dict(row) for row in (client or get_client()).query(sql, job_config=config).result()]
