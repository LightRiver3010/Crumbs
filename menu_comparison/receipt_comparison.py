"""Historical actual-paid receipt savings engine and comparison cache writer.

Computes signed savings strictly over confirmed receipt lines that uniquely match
unverified-free `displayed` listings on both Uber Eats and DoorDash in the nearest
retained historical snapshots:

    Savings = actual_paid_for_compared_items - SUM(quantity * min(ue_price, dd_price))

Delivery charges, service fees, taxes, tips, and order-level promos are excluded.
Partial coverage, snapshot dates, signed gaps, and red flags are reported explicitly.
"""
from collections import Counter
import hashlib
import json

from google.cloud import bigquery

from menu_comparison.catalog import configured_sources
from menu_comparison.history import (
    ESTIMATED_LABEL,
    PROVIDERS,
    SAME_DAY_LABEL,
    get_historical_menus,
)
from menu_comparison.restaurant import (
    has_unverified_options,
    index_provider_items,
    name_key,
    row_name,
    valid_price,
)
from receipt_extraction.repository import match_configured_restaurant_id
from receipt_extraction.schemas import canonical_provider
from shared.bigquery import get_client
import shared.settings as settings

CALCULATION_VERSION = "v2-hist-actual-paid-1"
SUPPORTED_CURRENCY = "USD"
STALE_GAP_FLAG_DAYS = 7

EXCLUSION_LABELS = {
    "missing_restaurant_id": "Restaurant is not matched to a configured branch",
    "missing_provider": "Delivery platform (Uber Eats / DoorDash) is unresolved",
    "missing_currency": "Order currency is unresolved",
    "missing_order_date": "Order date or timestamp is unresolved",
    "unsupported_currency": "Non-USD currency cannot be compared against USD menus",
    "missing_menu_snapshots": "No retained approved Uber Eats or DoorDash snapshots available",
    "missing_ubereats_snapshot": "No retained approved Uber Eats snapshot available",
    "missing_doordash_snapshot": "No retained approved DoorDash snapshot available",
    "missing_item_name": "Item line has no visible name",
    "missing_quantity": "Item quantity is missing (`NULL`); never defaulted to 1",
    "unknown_amount_basis": "Printed price basis (`unit` vs. `line`) is unresolved",
    "missing_receipt_amount": "Confirmed paid line/unit amount is missing",
    "ambiguous_menu_name": "Item name matches multiple listings inside a provider snapshot",
    "missing_on_both_menus": "Item not found on either Uber Eats or DoorDash menu snapshot",
    "missing_on_ubereats": "Item not found on the Uber Eats historical snapshot",
    "missing_on_doordash": "Item not found on the DoorDash historical snapshot",
    "invalid_menu_price": "Historical provider menu price is invalid or non-USD",
    "starting_price_unverified_options": "Menu price is a starting-at (`+`) price with unverified options",
}


def _line_actual_paid_cents(item, quantity):
    """Derive confirmed actual spend in integer cents from `amount_basis` cleanly."""
    basis = (item.get("amount_basis") or "unknown").strip().lower()
    raw_amt = item.get("receipt_amount_cents") if "receipt_amount_cents" in item else item.get("price_cents")
    confirmed_line = item.get("confirmed_line_cents")
    confirmed_unit = item.get("confirmed_unit_cents")

    if basis == "line":
        amount = confirmed_line if confirmed_line is not None else raw_amt
        if type(amount) is not int or amount < 0:
            return None, "missing_receipt_amount"
        return amount, None
    if basis == "unit":
        unit_amount = confirmed_unit if confirmed_unit is not None else raw_amt
        if type(unit_amount) is not int or unit_amount < 0:
            return None, "missing_receipt_amount"
        return quantity * unit_amount, None
    return None, "unknown_amount_basis"


def _source_generation_hash(ubereats_sel, doordash_sel):
    """Hash selected provider snapshot IDs to invalidate cache on snapshot changes."""
    ue_id = (ubereats_sel or {}).get("snapshot_id") or ""
    dd_id = (doordash_sel or {}).get("snapshot_id") or ""
    return hashlib.sha256(f"{ue_id}|{dd_id}".encode("utf-8")).hexdigest()


def _prepare_orders_for_history(orders, sources=None):
    """Return normalized copies resolving only exact `restaurant_id` matches when absent."""
    source_list = configured_sources() if sources is None else sources
    prepared = []
    for index, order in enumerate(orders or []):
        copy = dict(order)
        copy.setdefault("order_id", f"order-{index}")
        if not (copy.get("restaurant_id") or "").strip():
            copy["restaurant_id"] = match_configured_restaurant_id(
                copy.get("original_restaurant_text") or copy.get("restaurant"),
                sources=source_list,
            )
        if "currency" not in copy:
            copy["currency"] = SUPPORTED_CURRENCY
        prepared.append(copy)
    return prepared


def _compare_single_order(order, history_entry):
    """Evaluate one confirmed order against its selected historical provider snapshots."""
    order_id = order["order_id"]
    items = list(order.get("items") or [])
    provider = canonical_provider(order.get("provider"))
    currency = (order.get("currency") or "").strip().upper() if order.get("currency") else None

    providers_sel = (history_entry or {}).get("providers", {})
    ue_sel = providers_sel.get("ubereats")
    dd_sel = providers_sel.get("doordash")

    order_blocker = None
    if not order.get("restaurant_id"):
        order_blocker = "missing_restaurant_id"
    elif provider is None:
        order_blocker = "missing_provider"
    elif currency != SUPPORTED_CURRENCY:
        order_blocker = "unsupported_currency" if currency else "missing_currency"
    elif not history_entry or not history_entry.get("eligible"):
        order_blocker = (history_entry or {}).get("reason") or "missing_order_date"
    elif ue_sel is None and dd_sel is None:
        order_blocker = "missing_menu_snapshots"
    elif ue_sel is None:
        order_blocker = "missing_ubereats_snapshot"
    elif dd_sel is None:
        order_blocker = "missing_doordash_snapshot"

    compared_lines = []
    excluded_lines = []

    if order_blocker:
        for idx, item in enumerate(items, start=1):
            raw = item.get("original_name") or item.get("name") or "Unnamed item"
            excluded_lines.append({
                "line_number": item.get("line_number") or idx,
                "name": raw,
                "reason": order_blocker,
                "reason_label": EXCLUSION_LABELS.get(order_blocker, order_blocker),
            })
    else:
        ue_index = index_provider_items(ue_sel.get("items", []))
        dd_index = index_provider_items(dd_sel.get("items", []))

        for idx, item in enumerate(items, start=1):
            line_num = item.get("line_number") or idx
            raw_name = item.get("original_name") or item.get("name") or ""
            norm_name = name_key(item.get("normalized_name") or raw_name)
            quantity = item.get("quantity")

            def _exclude(reason):
                excluded_lines.append({
                    "line_number": line_num,
                    "name": raw_name or "Unnamed item",
                    "reason": reason,
                    "reason_label": EXCLUSION_LABELS.get(reason, reason),
                })

            if not norm_name:
                _exclude("missing_item_name")
                continue
            if type(quantity) is not int or quantity < 1:
                _exclude("missing_quantity")
                continue
            actual_line_cents, amt_error = _line_actual_paid_cents(item, quantity)
            if amt_error:
                _exclude(amt_error)
                continue

            ue_ambig = norm_name in ue_index["ambiguous"]
            dd_ambig = norm_name in dd_index["ambiguous"]
            if ue_ambig or dd_ambig:
                _exclude("ambiguous_menu_name")
                continue

            ue_row = ue_index["unique"].get(norm_name)
            dd_row = dd_index["unique"].get(norm_name)
            if ue_row is None and dd_row is None:
                _exclude("missing_on_both_menus")
                continue
            if ue_row is None:
                _exclude("missing_on_ubereats")
                continue
            if dd_row is None:
                _exclude("missing_on_doordash")
                continue

            if not valid_price(ue_row) or not valid_price(dd_row):
                _exclude("invalid_menu_price")
                continue
            if has_unverified_options(ue_row) or has_unverified_options(dd_row):
                _exclude("starting_price_unverified_options")
                continue

            ue_unit = ue_row["price_cents"]
            dd_unit = dd_row["price_cents"]
            cheaper_unit = min(ue_unit, dd_unit)
            split_baseline_cents = quantity * cheaper_unit
            line_savings_cents = actual_line_cents - split_baseline_cents
            compared_lines.append({
                "line_number": line_num,
                "name": raw_name,
                "normalized_name": norm_name,
                "quantity": quantity,
                "amount_basis": (item.get("amount_basis") or "").strip().lower(),
                "actual_line_cents": actual_line_cents,
                "ubereats_unit_cents": ue_unit,
                "doordash_unit_cents": dd_unit,
                "ubereats_menu_name": row_name(ue_row),
                "doordash_menu_name": row_name(dd_row),
                "cheaper_provider": (
                    "same" if ue_unit == dd_unit else ("ubereats" if ue_unit < dd_unit else "doordash")
                ),
                "cheaper_unit_cents": cheaper_unit,
                "split_baseline_cents": split_baseline_cents,
                "savings_cents": line_savings_cents,
            })

    actual_compared_cents = sum(c["actual_line_cents"] for c in compared_lines) if compared_lines else None
    cheapest_split_cents = sum(c["split_baseline_cents"] for c in compared_lines) if compared_lines else None
    savings_cents = (
        actual_compared_cents - cheapest_split_cents
        if actual_compared_cents is not None and cheapest_split_cents is not None
        else None
    )

    red_flags = []
    if order_blocker:
        red_flags.append({
            "code": order_blocker,
            "severity": "info",
            "message": f"Order excluded: {EXCLUSION_LABELS.get(order_blocker, order_blocker)}.",
        })
    if excluded_lines and not order_blocker:
        counts = Counter(e["reason"] for e in excluded_lines)
        reasons_txt = ", ".join(f"{cnt}x {EXCLUSION_LABELS.get(r, r).lower()}" for r, cnt in counts.items())
        red_flags.append({
            "code": "partial_coverage",
            "severity": "info",
            "message": f"Partial coverage: {len(compared_lines)} of {len(items)} lines compared ({reasons_txt}).",
        })

    for prov in PROVIDERS:
        sel = providers_sel.get(prov)
        if sel is None:
            continue
        if sel.get("is_future"):
            red_flags.append({
                "code": "future_snapshot_used",
                "severity": "warning",
                "message": (
                    f"{prov.title()} menu snapshot ({sel['observed_date_ny']}) was captured "
                    f"+{sel['day_gap']} day(s) AFTER your order date."
                ),
            })
        elif sel.get("abs_day_gap", 0) > STALE_GAP_FLAG_DAYS:
            red_flags.append({
                "code": "stale_snapshot_gap",
                "severity": "warning",
                "message": (
                    f"{prov.title()} menu snapshot ({sel['observed_date_ny']}) is "
                    f"{sel['abs_day_gap']} day(s) from your order date."
                ),
            })

    if savings_cents is not None and savings_cents < 0:
        red_flags.append({
            "code": "negative_savings",
            "severity": "info",
            "message": (
                f"You paid ${abs(savings_cents) / 100:.2f} less than the split-menu minimum "
                "(item discount, membership pricing, or historical price change)."
            ),
        })

    order_total = order.get("total_cents")
    if actual_compared_cents is not None and order_total is not None and actual_compared_cents > order_total:
        red_flags.append({
            "code": "compared_exceeds_order_total",
            "severity": "warning",
            "message": (
                f"Compared item spend (${actual_compared_cents / 100:.2f}) exceeds receipt total "
                f"(${order_total / 100:.2f}); verify `amount_basis` or order-level discounts."
            ),
        })

    if (
        actual_compared_cents is not None
        and cheapest_split_cents
        and actual_compared_cents > cheapest_split_cents * 2
    ):
        red_flags.append({
            "code": "large_paid_discrepancy",
            "severity": "warning",
            "message": "Paid item spend is over 2x the menu baseline; double-check `unit` vs. `line` basis and quantities.",
        })

    exclusion_counts = dict(Counter(e["reason"] for e in excluded_lines))
    return {
        "order_id": order_id,
        "restaurant_id": order.get("restaurant_id"),
        "restaurant": order.get("restaurant") or order.get("original_restaurant_text"),
        "provider": provider,
        "order_date": (history_entry or {}).get("order_date") or order.get("order_date"),
        "order_at": (history_entry or {}).get("order_at") or order.get("order_at"),
        "input_version": order.get("input_version"),
        "calculation_version": CALCULATION_VERSION,
        "source_generation": _source_generation_hash(ue_sel, dd_sel),
        "eligible": order_blocker is None,
        "order_blocker": order_blocker,
        "freshness_summary": (history_entry or {}).get("freshness_summary"),
        "snapshots": {
            "ubereats": {k: v for k, v in ue_sel.items() if k != "items"} if ue_sel else None,
            "doordash": {k: v for k, v in dd_sel.items() if k != "items"} if dd_sel else None,
        },
        "total_lines": len(items),
        "comparable_line_count": len(compared_lines),
        "excluded_line_count": len(excluded_lines),
        "partial_coverage": len(items) > 0 and len(excluded_lines) > 0,
        "exclusion_counts": exclusion_counts,
        "compared_lines": compared_lines,
        "excluded_lines": excluded_lines,
        "actual_compared_cents": actual_compared_cents,
        "cheapest_split_cents": cheapest_split_cents,
        "savings_cents": savings_cents,
        "red_flags": red_flags,
    }


def compare_orders_historically(
    orders,
    *,
    historical_menus=None,
    sources=None,
    persist_cache=False,
    client=None,
    dataset=None,
    project=None,
):
    """Compare confirmed orders against nearest historical snapshots and actual paid amounts."""
    prepared_orders = _prepare_orders_for_history(orders, sources=sources)
    if historical_menus is None:
        historical_menus = get_historical_menus(
            prepared_orders,
            include_items=True,
            client=client,
            dataset=dataset,
            project=project,
        )

    order_results = [
        _compare_single_order(order, historical_menus.get(order["order_id"]))
        for order in prepared_orders
    ]

    if persist_cache and order_results:
        cache_comparison_results(order_results, client=client, dataset=dataset, project=project)

    comparable_orders = [r for r in order_results if r["comparable_line_count"] > 0]
    total_lines = sum(r["total_lines"] for r in order_results)
    comparable_lines = sum(r["comparable_line_count"] for r in order_results)
    excluded_lines = sum(r["excluded_line_count"] for r in order_results)
    actual_compared_cents = sum(r["actual_compared_cents"] for r in comparable_orders)
    cheapest_split_cents = sum(r["cheapest_split_cents"] for r in comparable_orders)
    savings_cents = actual_compared_cents - cheapest_split_cents if comparable_orders else 0

    exclusion_summary = Counter()
    all_flags = []
    for res in order_results:
        exclusion_summary.update(res["exclusion_counts"])
        all_flags.extend({**flag, "order_id": res["order_id"]} for flag in res["red_flags"])

    return {
        "calculation_version": CALCULATION_VERSION,
        "total_orders": len(order_results),
        "comparable_orders": len(comparable_orders),
        "total_lines": total_lines,
        "comparable_lines": comparable_lines,
        "excluded_lines": excluded_lines,
        "has_partial_coverage": excluded_lines > 0,
        "actual_compared_cents": actual_compared_cents if comparable_orders else None,
        "cheapest_split_cents": cheapest_split_cents if comparable_orders else None,
        "savings_cents": savings_cents,
        "exclusion_summary": dict(exclusion_summary),
        "red_flags": all_flags,
        "order_results": order_results,
    }


def cache_comparison_results(order_results, *, client=None, dataset=None, project=None):
    """Persist derived comparison summaries per `(order_id, input_version, calculation_version, source_generation)`."""
    cacheable = [r for r in order_results if r.get("input_version")]
    if not cacheable:
        return 0
    ds = dataset or settings.V2_DATASET
    table = settings.table_ref("comparison_results", dataset=ds, project=project, role="v2", backend_version="v2")
    payload_rows = []
    for res in cacheable:
        ue = res["snapshots"].get("ubereats") or {}
        dd = res["snapshots"].get("doordash") or {}
        ue_obs = ue.get("observed_at")
        dd_obs = dd.get("observed_at")
        payload_rows.append({
            "order_id": res["order_id"],
            "input_version": res["input_version"],
            "calculation_version": res["calculation_version"],
            "ubereats_snapshot_id": ue.get("snapshot_id"),
            "ubereats_observed_at": ue_obs.isoformat() if hasattr(ue_obs, "isoformat") else ue_obs,
            "doordash_snapshot_id": dd.get("snapshot_id"),
            "doordash_observed_at": dd_obs.isoformat() if hasattr(dd_obs, "isoformat") else dd_obs,
            "source_generation": res["source_generation"],
            "comparable_line_count": res["comparable_line_count"],
            "excluded_reasons_json": json.dumps(res["exclusion_counts"], sort_keys=True),
            "actual_compared_cents": res["actual_compared_cents"],
            "cheapest_split_cents": res["cheapest_split_cents"],
            "savings_cents": res["savings_cents"],
            "details_json": json.dumps(
                {
                    "compared_lines": res["compared_lines"],
                    "excluded_lines": res["excluded_lines"],
                    "red_flags": res["red_flags"],
                    "freshness_summary": res["freshness_summary"],
                },
                sort_keys=True,
                default=str,
            ),
        })

    sql = f"""
    BEGIN TRANSACTION;

    DELETE FROM {table}
    WHERE calculation_version = @calc_version
      AND order_id IN UNNEST(@order_ids);

    INSERT INTO {table} (
      order_id, input_version, calculation_version,
      ubereats_snapshot_id, ubereats_observed_at,
      doordash_snapshot_id, doordash_observed_at,
      source_generation, comparable_line_count, excluded_reasons_json,
      actual_compared_cents, cheapest_split_cents, savings_cents,
      details_json, computed_at
    )
    SELECT
      JSON_VALUE(r, '$.order_id'),
      JSON_VALUE(r, '$.input_version'),
      JSON_VALUE(r, '$.calculation_version'),
      JSON_VALUE(r, '$.ubereats_snapshot_id'),
      SAFE_CAST(JSON_VALUE(r, '$.ubereats_observed_at') AS TIMESTAMP),
      JSON_VALUE(r, '$.doordash_snapshot_id'),
      SAFE_CAST(JSON_VALUE(r, '$.doordash_observed_at') AS TIMESTAMP),
      JSON_VALUE(r, '$.source_generation'),
      SAFE_CAST(JSON_VALUE(r, '$.comparable_line_count') AS INT64),
      JSON_VALUE(r, '$.excluded_reasons_json'),
      SAFE_CAST(JSON_VALUE(r, '$.actual_compared_cents') AS INT64),
      SAFE_CAST(JSON_VALUE(r, '$.cheapest_split_cents') AS INT64),
      SAFE_CAST(JSON_VALUE(r, '$.savings_cents') AS INT64),
      JSON_VALUE(r, '$.details_json'),
      CURRENT_TIMESTAMP()
    FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@rows))) r;

    COMMIT TRANSACTION;
    """
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("calc_version", "STRING", CALCULATION_VERSION),
            bigquery.ArrayQueryParameter("order_ids", "STRING", sorted({r["order_id"] for r in payload_rows})),
            bigquery.ScalarQueryParameter("rows", "STRING", json.dumps(payload_rows)),
        ]
    )
    (client or get_client()).query(sql, job_config=job_config).result(timeout=60)
    return len(payload_rows)
