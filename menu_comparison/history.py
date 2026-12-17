"""Batched historical menu snapshot lookup independent of `current_menus`.

Historical receipt comparisons select the nearest retained `approved` snapshot
independently for Uber Eats and DoorDash using `America/New_York` calendar
dates (for date-only orders) or exact UTC instant distance (for timestamped
orders), without falling back to `current_menus` or imposing a max age gap.
"""
from collections import defaultdict
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from google.cloud import bigquery

from shared.bigquery import get_client
import shared.settings as settings

NY_TZ = ZoneInfo("America/New_York")
UTC = timezone.utc
PROVIDERS = ("ubereats", "doordash")
SUPPORTED_CURRENCY = "USD"
SAME_DAY_LABEL = "same-day observation"
ESTIMATED_LABEL = "estimated from nearest retained snapshot"


def _field(obj, key, default=None):
    """Read `key` from a mapping or attribute object."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _has_field(obj, key):
    """Return True when `obj` explicitly defines `key`."""
    return key in obj if isinstance(obj, dict) else hasattr(obj, key)


def _to_utc(value):
    """Normalize an aware/naive datetime or ISO-8601 string into UTC datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _to_ny_date(value):
    """Convert a datetime/ISO string in UTC or any tz into its `America/New_York` date."""
    utc_dt = _to_utc(value)
    if utc_dt is None:
        return None
    return utc_dt.astimezone(NY_TZ).date()


def _to_date(value):
    """Parse a date, datetime, or YYYY-MM-DD string into a calendar `date`."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _to_ny_date(value)
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if "T" in text or " " in text:
            return _to_ny_date(text)
        return date.fromisoformat(text)
    return None


def _parse_order_target(order, index):
    """Extract validated restaurant, currency, context, and timing fields from an order."""
    order_id = _field(order, "order_id") or f"order-{index}"
    restaurant_id = (_field(order, "restaurant_id") or "").strip() or None
    if _has_field(order, "currency"):
        raw_currency = _field(order, "currency")
        currency = raw_currency.strip().upper() if isinstance(raw_currency, str) and raw_currency.strip() else None
    else:
        currency = SUPPORTED_CURRENCY

    raw_mode = _field(order, "fulfillment_mode")
    requested_mode = raw_mode.strip().upper() if isinstance(raw_mode, str) and raw_mode.strip() else None

    raw_precision = (_field(order, "date_precision") or "").strip().lower()
    order_at = _to_utc(_field(order, "order_at"))
    order_date = _to_date(_field(order, "order_date"))

    if not restaurant_id:
        return {"order_id": order_id, "eligible": False, "reason": "missing_restaurant_id"}
    if not currency:
        return {"order_id": order_id, "eligible": False, "reason": "missing_currency"}
    if currency != SUPPORTED_CURRENCY:
        return {"order_id": order_id, "eligible": False, "reason": "unsupported_currency", "currency": currency}
    if raw_precision == "unknown":
        return {"order_id": order_id, "eligible": False, "reason": "missing_order_date", "currency": currency}

    if raw_precision == "timestamp":
        if order_at is None:
            return {"order_id": order_id, "eligible": False, "reason": "missing_order_timestamp", "currency": currency}
        precision = "timestamp"
        target_ny_date = _to_ny_date(order_at)
    elif raw_precision == "date":
        if order_date is None and order_at is not None:
            order_date = _to_ny_date(order_at)
        if order_date is None:
            return {"order_id": order_id, "eligible": False, "reason": "missing_order_date", "currency": currency}
        precision = "date"
        target_ny_date = order_date
    elif order_at is not None:
        precision = "timestamp"
        target_ny_date = _to_ny_date(order_at)
    elif order_date is not None:
        precision = "date"
        target_ny_date = order_date
    else:
        return {"order_id": order_id, "eligible": False, "reason": "missing_order_date", "currency": currency}

    return {
        "order_id": order_id,
        "eligible": True,
        "reason": None,
        "restaurant_id": restaurant_id,
        "currency": currency,
        "requested_mode": requested_mode,
        "date_precision": precision,
        "order_at": order_at,
        "order_date": target_ny_date,
    }


def _choose_context_snapshots(candidates, requested_mode=None):
    """Enforce ordering context parity (`DELIVERY` first; never mix pickup and delivery)."""
    if requested_mode:
        filtered = [c for c in candidates if (c.get("fulfillment_mode") or "").strip().upper() == requested_mode]
        return requested_mode, filtered

    available_modes = {
        (c.get("fulfillment_mode") or "").strip().upper()
        for c in candidates
        if (c.get("fulfillment_mode") or "").strip()
    }
    if not available_modes:
        return None, []
    if "DELIVERY" in available_modes:
        chosen = "DELIVERY"
    elif "PICKUP" in available_modes:
        chosen = "PICKUP"
    else:
        chosen = sorted(available_modes)[0]
    filtered = [c for c in candidates if (c.get("fulfillment_mode") or "").strip().upper() == chosen]
    return chosen, filtered


def _rank_candidate_key(candidate, precision, target_utc, target_ny_date):
    """Build deterministic ranking key honoring exact/date rules and tie-breakers."""
    obs_utc = _to_utc(candidate["observed_at"])
    obs_ny_date = _to_ny_date(obs_utc)
    approved_utc = _to_utc(candidate.get("approved_at")) or obs_utc
    snapshot_id = str(candidate["snapshot_id"])

    if precision == "timestamp":
        sec_gap = int((obs_utc - target_utc).total_seconds())
        return (
            abs(sec_gap),
            obs_utc.timestamp(),
            -approved_utc.timestamp(),
            snapshot_id,
        )

    day_gap = (obs_ny_date - target_ny_date).days
    return (
        abs(day_gap),
        obs_ny_date.toordinal(),
        -obs_utc.timestamp(),
        -approved_utc.timestamp(),
        snapshot_id,
    )


def _annotate_selection(candidate, target, items_by_snapshot):
    """Attach date gap metadata, freshness label, and optional loaded menu rows."""
    obs_utc = _to_utc(candidate["observed_at"])
    obs_ny_date = _to_ny_date(obs_utc)
    day_gap = (obs_ny_date - target["order_date"]).days
    seconds_gap = (
        int((obs_utc - target["order_at"]).total_seconds())
        if target["date_precision"] == "timestamp" and target["order_at"] is not None
        else None
    )
    is_future = (seconds_gap > 0) if seconds_gap is not None else (day_gap > 0)
    freshness = SAME_DAY_LABEL if day_gap == 0 else ESTIMATED_LABEL
    snapshot_id = str(candidate["snapshot_id"])
    rows = items_by_snapshot.get(snapshot_id, []) if items_by_snapshot is not None else []
    return {
        "snapshot_id": snapshot_id,
        "raw_run_id": candidate.get("raw_run_id"),
        "source_id": candidate.get("source_id"),
        "restaurant_id": candidate.get("restaurant_id"),
        "provider": candidate.get("provider"),
        "provider_store_id": candidate.get("provider_store_id"),
        "fulfillment_mode": (candidate.get("fulfillment_mode") or "").strip().upper() or None,
        "currency": (candidate.get("currency") or "").strip().upper() or None,
        "source_url": candidate.get("source_url"),
        "observed_at": obs_utc,
        "observed_date_ny": obs_ny_date,
        "day_gap": day_gap,
        "abs_day_gap": abs(day_gap),
        "seconds_gap": seconds_gap,
        "is_future": is_future,
        "freshness_label": freshness,
        "items": [dict(row) for row in rows],
    }


def select_historical_snapshots(orders, candidate_snapshots, *, snapshot_items=None):
    """Select nearest retained approved snapshots per order from in-memory candidate headers.

    Args:
        orders: Sequence of order mappings/objects containing `order_id`,
            `restaurant_id`, optional `currency`, optional `fulfillment_mode`,
            and `order_at` / `order_date` + `date_precision`.
        candidate_snapshots: Sequence of `menu_snapshots` header dicts (only
            `status == 'approved'` and non-expired rows are eligible).
        snapshot_items: Optional mapping `{snapshot_id: [price_rows...]}`.

    Returns:
        Dict keyed by `order_id` with independent `ubereats` / `doordash`
        selections, gaps, labels, and loaded items.
    """
    eligible_headers = [
        snap for snap in candidate_snapshots
        if (snap.get("status") or "").strip().lower() == "approved"
        and not snap.get("expired_at")
        and _to_utc(snap.get("observed_at")) is not None
    ]
    by_restaurant_currency = defaultdict(list)
    for snap in eligible_headers:
        key = (
            (snap.get("restaurant_id") or "").strip(),
            (snap.get("currency") or "").strip().upper(),
        )
        by_restaurant_currency[key].append(snap)

    results = {}
    for index, order in enumerate(orders):
        target = _parse_order_target(order, index)
        order_id = target["order_id"]
        if not target["eligible"]:
            results[order_id] = {
                "order_id": order_id,
                "eligible": False,
                "reason": target["reason"],
                "restaurant_id": _field(order, "restaurant_id"),
                "currency": target.get("currency"),
                "date_precision": _field(order, "date_precision"),
                "order_date": _to_date(_field(order, "order_date")),
                "order_at": _to_utc(_field(order, "order_at")),
                "fulfillment_mode": target.get("requested_mode"),
                "providers": {provider: None for provider in PROVIDERS},
                "freshness_summary": None,
            }
            continue

        restaurant_candidates = by_restaurant_currency.get(
            (target["restaurant_id"], target["currency"]),
            [],
        )
        chosen_context, context_candidates = _choose_context_snapshots(
            restaurant_candidates,
            requested_mode=target["requested_mode"],
        )

        selected_by_provider = {}
        for provider in PROVIDERS:
            provider_candidates = [
                c for c in context_candidates
                if (c.get("provider") or "").strip().lower() == provider
            ]
            if not provider_candidates:
                selected_by_provider[provider] = None
                continue
            best = min(
                provider_candidates,
                key=lambda c: _rank_candidate_key(
                    c,
                    target["date_precision"],
                    target["order_at"],
                    target["order_date"],
                ),
            )
            selected_by_provider[provider] = _annotate_selection(best, target, snapshot_items)

        selected_list = [s for s in selected_by_provider.values() if s is not None]
        if len(selected_list) == len(PROVIDERS) and all(s["freshness_label"] == SAME_DAY_LABEL for s in selected_list):
            freshness_summary = SAME_DAY_LABEL
        elif selected_list:
            freshness_summary = ESTIMATED_LABEL
        else:
            freshness_summary = None

        results[order_id] = {
            "order_id": order_id,
            "eligible": True,
            "reason": None,
            "restaurant_id": target["restaurant_id"],
            "currency": target["currency"],
            "date_precision": target["date_precision"],
            "order_date": target["order_date"],
            "order_at": target["order_at"],
            "fulfillment_mode": chosen_context or target["requested_mode"],
            "providers": selected_by_provider,
            "freshness_summary": freshness_summary,
        }
    return results


def _fetch_candidate_snapshots(client, restaurant_ids, currencies, *, dataset=None, project=None):
    """Fetch retained approved snapshot headers in one warehouse query."""
    snapshots_table = settings.table_ref(
        "menu_snapshots", dataset=dataset, project=project, role="v2", backend_version="v2"
    )
    expiry_table = settings.table_ref(
        "snapshot_expiry_ledger", dataset=dataset, project=project, role="v2", backend_version="v2"
    )
    sql = f"""
    SELECT
      s.snapshot_id,
      s.raw_run_id,
      s.source_id,
      s.restaurant_id,
      s.provider,
      s.provider_store_id,
      s.fulfillment_mode,
      s.currency,
      s.source_url,
      s.observed_at,
      s.approved_at,
      s.parser_version,
      s.transform_version,
      s.status
    FROM {snapshots_table} s
    LEFT JOIN {expiry_table} e
      ON e.snapshot_id = s.snapshot_id
    WHERE s.status = 'approved'
      AND e.snapshot_id IS NULL
      AND s.restaurant_id IN UNNEST(@restaurant_ids)
      AND s.currency IN UNNEST(@currencies)
    """
    job = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ArrayQueryParameter("restaurant_ids", "STRING", sorted(restaurant_ids)),
            bigquery.ArrayQueryParameter("currencies", "STRING", sorted(currencies)),
        ],
        maximum_bytes_billed=100 * 1024**2,
    )
    return [dict(row) for row in client.query(sql, job_config=job).result(timeout=60)]


def _fetch_snapshot_items(client, snapshot_ids, *, dataset=None, project=None):
    """Fetch `fact_menu_prices` rows for the distinct selected snapshots in one query."""
    prices_table = settings.table_ref(
        "fact_menu_prices", dataset=dataset, project=project, role="v2", backend_version="v2"
    )
    items_table = settings.table_ref(
        "dim_menu_items", dataset=dataset, project=project, role="v2", backend_version="v2"
    )
    sql = f"""
    SELECT
      p.observation_id,
      p.snapshot_id,
      p.menu_item_id,
      m.source_item_id,
      m.fulfillment_mode,
      p.observed_name,
      p.observed_name AS item_name,
      p.normalized_name,
      p.price_cents,
      p.currency,
      p.price_kind,
      p.options_metadata,
      p.category,
      p.observed_at,
      CAST(NULL AS STRING) AS variant
    FROM {prices_table} p
    LEFT JOIN {items_table} m
      ON m.menu_item_id = p.menu_item_id
    WHERE p.snapshot_id IN UNNEST(@snapshot_ids)
    ORDER BY p.snapshot_id, p.observed_name, p.observation_id
    """
    job = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ArrayQueryParameter("snapshot_ids", "STRING", sorted(snapshot_ids)),
        ],
        maximum_bytes_billed=100 * 1024**2,
    )
    grouped = defaultdict(list)
    for row in client.query(sql, job_config=job).result(timeout=60):
        record = dict(row)
        if "item_name" not in record and record.get("observed_name") is not None:
            record["item_name"] = record["observed_name"]
        grouped[record["snapshot_id"]].append(record)
    return grouped


def get_historical_menus(orders, *, include_items=True, client=None, dataset=None, project=None):
    """Select nearest historical snapshots for a batch of orders using <=2 warehouse queries."""
    if not orders:
        return {}

    parsed = [_parse_order_target(order, index) for index, order in enumerate(orders)]
    eligible_targets = [target for target in parsed if target["eligible"]]
    if not eligible_targets:
        return select_historical_snapshots(orders, [])

    restaurant_ids = {t["restaurant_id"] for t in eligible_targets}
    currencies = {t["currency"] for t in eligible_targets}
    bq_client = client or get_client()

    candidates = _fetch_candidate_snapshots(
        bq_client,
        restaurant_ids,
        currencies,
        dataset=dataset,
        project=project,
    )
    preliminary = select_historical_snapshots(orders, candidates, snapshot_items=None)
    if not include_items:
        return preliminary

    selected_ids = {
        selection["snapshot_id"]
        for order_result in preliminary.values()
        for selection in order_result["providers"].values()
        if selection is not None
    }
    if not selected_ids:
        return preliminary

    items_by_snapshot = _fetch_snapshot_items(
        bq_client,
        selected_ids,
        dataset=dataset,
        project=project,
    )
    return select_historical_snapshots(orders, candidates, snapshot_items=items_by_snapshot)


def get_historical_menu(order, *, include_items=True, client=None, dataset=None, project=None):
    """Convenience wrapper selecting historical provider snapshots for one order."""
    result = get_historical_menus(
        [order],
        include_items=include_items,
        client=client,
        dataset=dataset,
        project=project,
    )
    return next(iter(result.values()))
