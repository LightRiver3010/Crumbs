"""Parameterized, transactional receipt saves, in-place corrections, and readers."""
from collections import defaultdict
from datetime import datetime, timezone
import json
from zoneinfo import ZoneInfo

from google.cloud import bigquery

from menu_comparison.catalog import configured_sources
from menu_comparison.restaurant import name_key, restaurant_label, restaurants
from receipt_extraction.deduplication import line_id, order_id, order_input_version
from receipt_extraction.schemas import Extraction, Order, canonical_provider
from shared.bigquery import get_client
from shared.paths import ROOT
import shared.settings as settings

_NY_TZ = ZoneInfo("America/New_York")


class ProviderReferenceCollisionError(ValueError):
    """Raised when an edit would reuse a `(provider, provider_reference)` owned by another order."""


def _resolve_backend_version(backend_version=None, dataset=None):
    """Resolve v1 (`receipts`) vs v2 normalized receipt tables."""
    if backend_version is not None:
        version = backend_version.strip().lower()
    elif dataset is not None and dataset != settings.RECEIPTS_DATASET:
        version = "v2"
    else:
        version = settings.BACKEND_VERSION
    if version not in ("v1", "v2"):
        raise ValueError(f"Unsupported backend_version '{version}'; expected 'v1' or 'v2'.")
    return version


def configured_restaurant_options(sources=None):
    """Return `{restaurant_id: display_name}` across configured restaurants."""
    source_list = configured_sources() if sources is None else sources
    grouped = restaurants(source_list)
    return {rid: restaurant_label(group) for rid, group in grouped.items()}


def match_configured_restaurant_id(restaurant_text, sources=None):
    """Return configured `restaurant_id` ONLY on exact unique normalized name match."""
    target = name_key(restaurant_text)
    if not target:
        return None
    matches = [
        rid
        for rid, label in configured_restaurant_options(sources).items()
        if name_key(label) == target
    ]
    return matches[0] if len(matches) == 1 else None


def _utc_iso(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=_NY_TZ)
    return value.astimezone(timezone.utc).isoformat()


def _utc_dt(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=_NY_TZ)
    return value.astimezone(timezone.utc)


def _prepare_v2_order_and_items(target_order_id, order, sources=None):
    """Normalize an `Order` into v2 `fact_orders` + `fact_order_items` dicts with `input_version`."""
    validated = order if isinstance(order, Order) else Order.model_validate(order)
    original_text = validated.restaurant.strip() if isinstance(validated.restaurant, str) and validated.restaurant.strip() else None
    resolved_rid = (
        validated.restaurant_id.strip()
        if isinstance(validated.restaurant_id, str) and validated.restaurant_id.strip()
        else match_configured_restaurant_id(original_text, sources=sources)
    )
    provider = canonical_provider(validated.provider) or (
        validated.provider.strip() if isinstance(validated.provider, str) and validated.provider.strip() else None
    )
    provider_ref = (
        validated.order_reference.strip()
        if isinstance(validated.order_reference, str) and validated.order_reference.strip()
        else None
    )
    order_at_utc = _utc_dt(validated.order_at)
    precision = validated.date_precision
    if not precision:
        if order_at_utc is not None:
            precision = "timestamp"
        elif validated.order_date is not None:
            precision = "date"
        else:
            precision = "unknown"

    item_rows = []
    for index, item in enumerate(validated.items, start=1):
        norm = name_key(item.name)
        item_rows.append({
            "line_id": line_id(target_order_id, index),
            "order_id": target_order_id,
            "line_number": index,
            "original_name": item.name,
            "normalized_name": norm,
            "quantity": item.quantity,
            "receipt_amount_cents": item.price_cents,
            "amount_basis": item.amount_basis,
            "confirmed_unit_cents": item.confirmed_unit_cents,
            "confirmed_line_cents": item.confirmed_line_cents,
        })

    order_row = {
        "order_id": target_order_id,
        "restaurant_id": resolved_rid,
        "original_restaurant_text": original_text,
        "provider": provider,
        "provider_reference": provider_ref,
        "order_date": validated.order_date.isoformat() if validated.order_date else None,
        "order_at": order_at_utc.isoformat() if order_at_utc else None,
        "date_precision": precision,
        "order_date_text": validated.order_date_text,
        "currency": validated.currency,
        "total_cents": validated.total_cents,
    }
    order_row["input_version"] = order_input_version({**order_row, "items": item_rows})
    return order_row, item_rows, validated


def setup(*, backend_version=None, dataset=None, project=None, client=None):
    version = _resolve_backend_version(backend_version=backend_version, dataset=dataset)
    bq_client = client or get_client()
    if version == "v2":
        ds = dataset or settings.V2_DATASET
        sql = settings.render_sql(ROOT / "sql/setup_v2_tables.sql", project=project, dataset=ds)
    else:
        sql = settings.render_sql(ROOT / "sql/setup_receipt_tables.sql", project=project, dataset=dataset or settings.RECEIPTS_DATASET)
    bq_client.query(sql).result()


def record_upload_extraction(
    session_id,
    upload,
    raw_uri,
    *,
    status="unconfirmed",
    payload=None,
    backend_version=None,
    dataset=None,
    project=None,
    client=None,
):
    """Record or update upload lifecycle state without confirming orders."""
    version = _resolve_backend_version(backend_version=backend_version, dataset=dataset)
    if version != "v2":
        return
    ds = dataset or settings.V2_DATASET
    table = settings.table_ref("upload_extractions", dataset=ds, project=project, role="v2", backend_version="v2")
    sql = f"""
    MERGE {table} T
    USING (SELECT @session AS session_id, @upload AS upload_id) S
    ON T.session_id = S.session_id AND T.upload_id = S.upload_id
    WHEN MATCHED AND T.confirmed_at IS NULL THEN UPDATE SET
      image_uri = COALESCE(@uri, T.image_uri),
      extraction_status = @status,
      raw_extraction_payload = COALESCE(@payload, T.raw_extraction_payload)
    WHEN NOT MATCHED THEN INSERT (
      session_id, upload_id, image_uri, uploaded_at, confirmed_at,
      image_deleted_at, image_delete_status, extraction_status, raw_extraction_payload
    ) VALUES (
      @session, @upload, @uri, CURRENT_TIMESTAMP(), NULL,
      NULL, NULL, @status, @payload
    )
    """
    params = [
        bigquery.ScalarQueryParameter("session", "STRING", session_id),
        bigquery.ScalarQueryParameter("upload", "STRING", upload),
        bigquery.ScalarQueryParameter("uri", "STRING", raw_uri),
        bigquery.ScalarQueryParameter("status", "STRING", status),
        bigquery.ScalarQueryParameter("payload", "STRING", payload),
    ]
    (client or get_client()).query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()


def save(
    session_id,
    upload,
    raw_uri,
    extraction,
    *,
    backend_version=None,
    dataset=None,
    project=None,
    client=None,
):
    """Atomically save confirmed upload links, orders, and item lines."""
    version = _resolve_backend_version(backend_version=backend_version, dataset=dataset)
    if version == "v1":
        orders = [
            dict(o.model_dump(mode="json"), order_id=order_id(session_id, upload, i, o))
            for i, o in enumerate(extraction.orders)
        ]
        ids = [o["order_id"] for o in orders]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate provider/order references: remove repeated orders before saving.")
        params = [
            bigquery.ScalarQueryParameter(k, "STRING", v)
            for k, v in {
                "session": session_id,
                "upload": upload,
                "uri": raw_uri,
                "payload": extraction.model_dump_json(),
                "orders": json.dumps(orders),
            }.items()
        ]
        proj = settings.validate_project_id(project or settings.PROJECT)
        sql = (ROOT / "sql/save_receipts.sql").read_text(encoding="utf-8").replace("{project}", proj)
        (client or get_client()).query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
        return [o["order_id"] for o in orders]

    order_rows = []
    item_rows = []
    sources = configured_sources()
    for i, order in enumerate(extraction.orders):
        oid = order_id(session_id, upload, i, order)
        order_row, order_items, _ = _prepare_v2_order_and_items(oid, order, sources=sources)
        order_rows.append(order_row)
        item_rows.extend(order_items)
    ids = [o["order_id"] for o in order_rows]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate provider/order references: remove repeated orders before saving.")

    ds = dataset or settings.V2_DATASET
    sql = settings.render_sql(ROOT / "sql/save_receipts_v2.sql", project=project, dataset=ds)
    params = [
        bigquery.ScalarQueryParameter("session", "STRING", session_id),
        bigquery.ScalarQueryParameter("upload", "STRING", upload),
        bigquery.ScalarQueryParameter("uri", "STRING", raw_uri),
        bigquery.ScalarQueryParameter("payload", "STRING", extraction.model_dump_json()),
        bigquery.ScalarQueryParameter("orders", "STRING", json.dumps(order_rows)),
        bigquery.ScalarQueryParameter("items", "STRING", json.dumps(item_rows)),
    ]
    try:
        (client or get_client()).query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
    except Exception as exc:
        if "collides" in str(exc).lower():
            raise ProviderReferenceCollisionError(
                "Another confirmed order in this session already uses that provider order reference."
            ) from exc
        raise
    return ids


def update_order(
    session_id,
    target_order_id,
    updated_order,
    *,
    backend_version=None,
    dataset=None,
    project=None,
    client=None,
):
    """Replace a saved order and its lines in place, preserving `order_id` atomically."""
    if not session_id or not target_order_id:
        raise ValueError("Session ID and order ID are required.")
    version = _resolve_backend_version(backend_version=backend_version, dataset=dataset)
    if version != "v2":
        raise ValueError("In-place order corrections require the v2 storage backend.")

    ds = dataset or settings.V2_DATASET
    bq_client = client or get_client()
    order_row, item_rows, validated = _prepare_v2_order_and_items(
        target_order_id, updated_order, sources=configured_sources()
    )

    if order_row["provider"] and order_row["provider_reference"]:
        orders_table = settings.table_ref(
            "fact_orders", dataset=ds, project=project, role="v2", backend_version="v2"
        )
        check_sql = f"""
        SELECT order_id
        FROM {orders_table}
        WHERE session_id = @session
          AND order_id != @order_id
          AND LOWER(provider) = LOWER(@provider)
          AND provider_reference = @provider_reference
        LIMIT 1
        """
        check_job = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("session", "STRING", session_id),
                bigquery.ScalarQueryParameter("order_id", "STRING", target_order_id),
                bigquery.ScalarQueryParameter("provider", "STRING", order_row["provider"]),
                bigquery.ScalarQueryParameter("provider_reference", "STRING", order_row["provider_reference"]),
            ],
            maximum_bytes_billed=20 * 1024**2,
        )
        collisions = list(bq_client.query(check_sql, job_config=check_job).result(timeout=60))
        if collisions:
            raise ProviderReferenceCollisionError(
                f"Order reference {order_row['provider_reference']!r} already belongs to another confirmed {order_row['provider']} order."
            )

    order_at_dt = _utc_dt(validated.order_at)
    sql = settings.render_sql(ROOT / "sql/update_order_v2.sql", project=project, dataset=ds)
    params = [
        bigquery.ScalarQueryParameter("session", "STRING", session_id),
        bigquery.ScalarQueryParameter("order_id", "STRING", target_order_id),
        bigquery.ScalarQueryParameter("restaurant_id", "STRING", order_row["restaurant_id"]),
        bigquery.ScalarQueryParameter("original_restaurant_text", "STRING", order_row["original_restaurant_text"]),
        bigquery.ScalarQueryParameter("provider", "STRING", order_row["provider"]),
        bigquery.ScalarQueryParameter("provider_reference", "STRING", order_row["provider_reference"]),
        bigquery.ScalarQueryParameter("order_date", "DATE", validated.order_date),
        bigquery.ScalarQueryParameter("order_at", "TIMESTAMP", order_at_dt),
        bigquery.ScalarQueryParameter("date_precision", "STRING", order_row["date_precision"]),
        bigquery.ScalarQueryParameter("order_date_text", "STRING", order_row["order_date_text"]),
        bigquery.ScalarQueryParameter("currency", "STRING", order_row["currency"]),
        bigquery.ScalarQueryParameter("total_cents", "INT64", order_row["total_cents"]),
        bigquery.ScalarQueryParameter("input_version", "STRING", order_row["input_version"]),
        bigquery.ScalarQueryParameter("items", "STRING", json.dumps(item_rows)),
    ]
    try:
        bq_client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).result(timeout=60)
    except Exception as exc:
        if "collides" in str(exc).lower():
            raise ProviderReferenceCollisionError(
                "Another confirmed order in this session already uses that provider order reference."
            ) from exc
        raise
    return order_row


def delete_upload(
    session_id,
    upload,
    *,
    backend_version=None,
    dataset=None,
    project=None,
    client=None,
):
    """Remove an upload link and delete orders only when no remaining `upload_orders` link exists."""
    version = _resolve_backend_version(backend_version=backend_version, dataset=dataset)
    if version != "v2":
        raise ValueError("Deleting individual uploads safely requires the v2 storage backend.")
    ds = dataset or settings.V2_DATASET
    sql = settings.render_sql(ROOT / "sql/delete_upload_v2.sql", project=project, dataset=ds)
    params = [
        bigquery.ScalarQueryParameter("session", "STRING", session_id),
        bigquery.ScalarQueryParameter("upload", "STRING", upload),
    ]
    (client or get_client()).query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).result(timeout=60)


def read_orders(
    session_id,
    *,
    backend_version=None,
    dataset=None,
    project=None,
    client=None,
):
    """Read confirmed orders for `session_id`, preserving `read_orders()` shape across v1 and v2."""
    version = _resolve_backend_version(backend_version=backend_version, dataset=dataset)
    bq_client = client or get_client()

    if version == "v1":
        orders_table = settings.table_ref(
            "user_orders", dataset=dataset, project=project, role="receipts", backend_version="v1"
        )
        config = bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("session", "STRING", session_id)],
            maximum_bytes_billed=100 * 1024**2,
        )
        rows = bq_client.query(
            f"SELECT * FROM {orders_table} WHERE session_id=@session ORDER BY saved_at,order_id",
            job_config=config,
        ).result()
        result = []
        for row in rows:
            order = dict(row)
            items = json.loads(order.pop("items_json") or "[]")
            for idx, item in enumerate(items, start=1):
                item.setdefault("line_number", idx)
                item.setdefault("original_name", item.get("name", ""))
                item.setdefault("normalized_name", name_key(item.get("name", "")))
                item.setdefault("receipt_amount_cents", item.get("price_cents"))
                item.setdefault("amount_basis", "unknown")
            order["items"] = items
            result.append(order)
        return result

    ds = dataset or settings.V2_DATASET
    orders_table = settings.table_ref("fact_orders", dataset=ds, project=project, role="v2", backend_version="v2")
    rest_table = settings.table_ref("dim_restaurants", dataset=ds, project=project, role="v2", backend_version="v2")
    items_table = settings.table_ref("fact_order_items", dataset=ds, project=project, role="v2", backend_version="v2")

    orders_sql = f"""
    SELECT
      o.order_id,
      o.session_id,
      o.restaurant_id,
      r.display_name AS restaurant_display_name,
      o.original_restaurant_text,
      o.provider,
      o.provider_reference,
      o.order_date,
      o.order_at,
      o.date_precision,
      o.order_date_text,
      o.currency,
      o.total_cents,
      o.input_version,
      o.updated_at
    FROM {orders_table} o
    LEFT JOIN {rest_table} r
      ON r.restaurant_id = o.restaurant_id
    WHERE o.session_id = @session
    ORDER BY o.updated_at, o.order_id
    """
    job_cfg = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("session", "STRING", session_id)],
        maximum_bytes_billed=100 * 1024**2,
    )
    order_rows = [dict(row) for row in bq_client.query(orders_sql, job_config=job_cfg).result(timeout=60)]
    if not order_rows:
        return []

    items_sql = f"""
    SELECT
      i.line_id,
      i.order_id,
      i.line_number,
      i.original_name,
      i.normalized_name,
      i.quantity,
      i.receipt_amount_cents,
      i.amount_basis,
      i.confirmed_unit_cents,
      i.confirmed_line_cents
    FROM {items_table} i
    JOIN {orders_table} o
      ON o.order_id = i.order_id
    WHERE o.session_id = @session
    ORDER BY i.order_id, i.line_number, i.line_id
    """
    items_by_order = defaultdict(list)
    for item_row in bq_client.query(items_sql, job_config=job_cfg).result(timeout=60):
        rec = dict(item_row)
        display_amount = (
            rec.get("confirmed_line_cents")
            if rec.get("confirmed_line_cents") is not None
            else rec.get("receipt_amount_cents")
        )
        items_by_order[rec["order_id"]].append({
            "line_id": rec["line_id"],
            "line_number": rec["line_number"],
            "original_name": rec["original_name"],
            "name": rec["original_name"],
            "normalized_name": rec["normalized_name"],
            "quantity": rec["quantity"],
            "receipt_amount_cents": rec["receipt_amount_cents"],
            "price_cents": display_amount,
            "amount_basis": rec["amount_basis"],
            "confirmed_unit_cents": rec["confirmed_unit_cents"],
            "confirmed_line_cents": rec["confirmed_line_cents"],
        })

    result = []
    for row in order_rows:
        order = dict(row)
        order["restaurant"] = order.get("restaurant_display_name") or order.get("original_restaurant_text")
        order["order_reference"] = order.get("provider_reference")
        order["saved_at"] = order.get("updated_at")
        order["items"] = items_by_order.get(order["order_id"], [])
        result.append(order)
    return result


if __name__ == "__main__":
    setup()
