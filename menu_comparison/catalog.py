"""Read configured source snapshots in one warehouse query; never fetch websites."""
import json

from google.cloud import bigquery
from shared.bigquery import get_client
from shared.paths import ROOT
import shared.settings as settings


def configured_sources():
    """Return all enabled sources expanded with `sources.json` defaults."""
    config = json.loads((ROOT / "config/sources.json").read_text(encoding="utf-8-sig"))
    return [{**config.get("defaults", {}), **source}
            for source in config["sources"]
            if isinstance(source, dict) and source.get("enabled", True)]


def _resolve_backend_version(backend_version=None, dataset=None):
    """Resolve whether to query v1 raw tables or the v2 `mart_current_menu` view."""
    if backend_version is not None:
        version = backend_version.strip().lower()
    elif dataset is not None and dataset != settings.RAW_DATASET:
        version = "v2"
    else:
        version = settings.BACKEND_VERSION
    if version not in ("v1", "v2"):
        raise ValueError(f"Unsupported backend_version '{version}'; expected 'v1' or 'v2'.")
    return version


def _build_v1_catalog_sql(*, dataset=None, raw_dataset=None, project=None):
    obs_table = settings.table_ref(
        "menu_observations",
        dataset=raw_dataset or dataset,
        project=project,
        role="raw",
        backend_version="v1",
    )
    runs_table = settings.table_ref(
        "ingestion_runs",
        dataset=raw_dataset or dataset,
        project=project,
        role="raw",
        backend_version="v1",
    )
    return f"""
    WITH sources AS (
      SELECT JSON_VALUE(s, '$.id') AS source_id,
        JSON_VALUE(s, '$.provider') AS provider,
        JSON_VALUE(s, '$.store_id') AS branch_id,
        JSON_VALUE(s, '$.url') AS source_url,
        JSON_VALUE(s, '$.currency') AS currency,
        JSON_VALUE(s, '$.fulfillment_mode') AS fulfillment_mode
      FROM UNNEST(JSON_QUERY_ARRAY(@sources)) s
    ), snapshots AS (
      SELECT s.source_id, o.* , r.status AS snapshot_status
      FROM {obs_table} o
      JOIN sources s USING(provider, branch_id, source_url, currency, fulfillment_mode)
      JOIN {runs_table} r USING(run_id)
      WHERE r.status IN ('success', 'success_partial_coverage')
    ), latest AS (
      SELECT source_id, run_id, MAX(observed_at) AS observed_at
      FROM snapshots GROUP BY source_id, run_id
      QUALIFY ROW_NUMBER() OVER (
        PARTITION BY source_id ORDER BY observed_at DESC, run_id DESC
      ) = 1
    )
    SELECT s.* FROM snapshots s JOIN latest USING(source_id, run_id)
    ORDER BY source_id, item_name, source_item_id
    """


def _build_v2_catalog_sql(*, dataset=None, project=None):
    mart_table = settings.table_ref(
        "mart_current_menu",
        dataset=dataset,
        project=project,
        role="v2",
        backend_version="v2",
    )
    return f"""
    WITH requested_sources AS (
      SELECT JSON_VALUE(s, '$.id') AS source_id
      FROM UNNEST(JSON_QUERY_ARRAY(@sources)) s
    )
    SELECT
      m.source_id,
      m.snapshot_id,
      m.published_at,
      m.raw_run_id,
      m.restaurant_id,
      m.restaurant_display_name,
      m.provider,
      m.provider_store_id,
      m.provider_store_id AS branch_id,
      m.fulfillment_mode,
      m.observed_at,
      m.source_url,
      m.snapshot_status,
      m.observation_id,
      m.menu_item_id,
      m.source_item_id,
      m.observed_name,
      m.observed_name AS item_name,
      m.normalized_name,
      m.price_cents,
      m.currency,
      m.price_kind,
      m.options_metadata,
      m.category,
      CAST(NULL AS STRING) AS variant
    FROM {mart_table} m
    JOIN requested_sources rs
      USING(source_id)
    ORDER BY m.source_id, m.observed_name, m.source_item_id
    """


def get_catalog(sources, *, backend_version=None, dataset=None, raw_dataset=None, project=None, client=None):
    """Fetch the latest approved snapshot rows per configured `source_id` in one query."""
    menus = {source["id"]: [] for source in sources}
    if not sources:
        return menus
    version = _resolve_backend_version(backend_version=backend_version, dataset=dataset)
    # Source IDs, not providers, keep different restaurants on the same platform apart.
    bindings = [
        {key: source[key] for key in ("id", "provider", "store_id", "url", "currency", "fulfillment_mode")}
        for source in sources
    ]
    if version == "v2":
        sql = _build_v2_catalog_sql(dataset=dataset, project=project)
    else:
        sql = _build_v1_catalog_sql(dataset=dataset, raw_dataset=raw_dataset, project=project)
    job = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("sources", "STRING", json.dumps(bindings))],
        maximum_bytes_billed=100 * 1024**2,
    )
    bq_client = client or get_client()
    for row in bq_client.query(sql, job_config=job).result(timeout=60):
        record = dict(row)
        source_id = record.pop("source_id")
        if "item_name" not in record and record.get("observed_name") is not None:
            record["item_name"] = record["observed_name"]
        if source_id in menus:
            menus[source_id].append(record)
    return menus
