"""Pure validation, normalization, and deterministic ID rules for menu ingestion."""
import hashlib
import re
import unicodedata

SUPPORTED_CURRENCIES = frozenset({"USD"})
VALID_PRICE_KINDS = frozenset({"displayed", "starting_price"})
INT64_MAX = 2**63 - 1


def normalize_item_name(name):
    """Normalize Unicode, whitespace, and case only; preserve numbers, sizes, and punctuation."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name or "")).strip().casefold()


def deterministic_snapshot_id(raw_run_id, parser_version, transform_version):
    """Compute a deterministic processed-snapshot ID from immutable raw run and code versions."""
    payload = f"{raw_run_id}|{parser_version}|{transform_version}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def deterministic_menu_item_id(source_id, provider, source_item_id):
    """Compute a stable listing key without hashing observed names or prices."""
    payload = f"{source_id}|{provider}|{source_item_id}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def deterministic_observation_id(snapshot_id, menu_item_id):
    """Compute a unique observation key for one menu item within one processed snapshot."""
    payload = f"{snapshot_id}|{menu_item_id}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def summarize_rejects(rejects):
    """Separate ignored customization options from failed menu listings."""
    excluded_options = 0
    failed_listings = 0
    for reject in rejects or ():
        if reject.get("severity") == "excluded_option":
            excluded_options += 1
        else:
            failed_listings += 1
    return excluded_options, failed_listings


def validate_source_identity(manifest, cfg):
    """Verify manifest metadata matches the configured source, store, and ordering context."""
    errors = []
    manifest_store = manifest.get("store_id", manifest.get("store_uuid"))
    if manifest_store != cfg["store_id"]:
        errors.append(f"Store ID mismatch: manifest={manifest_store!r}, config={cfg['store_id']!r}.")
    manifest_source = manifest.get("source_id", cfg["id"])
    if manifest_source != cfg["id"]:
        errors.append(f"Source ID mismatch: manifest={manifest_source!r}, config={cfg['id']!r}.")
    manifest_restaurant = manifest.get("restaurant_id", cfg.get("restaurant_id"))
    if cfg.get("restaurant_id") and manifest_restaurant != cfg["restaurant_id"]:
        errors.append(
            f"Restaurant ID mismatch: manifest={manifest_restaurant!r}, config={cfg['restaurant_id']!r}."
        )
    if manifest.get("provider", cfg["provider"]) != cfg["provider"]:
        errors.append("Provider mismatch between manifest and configuration.")
    if manifest.get("currency") != cfg["currency"]:
        errors.append(f"Currency mismatch: manifest={manifest.get('currency')!r}, config={cfg['currency']!r}.")
    if manifest.get("fulfillment_mode") != cfg["fulfillment_mode"]:
        errors.append("Fulfillment mode mismatch between manifest and configuration.")
    return errors


def validate_candidate_snapshot(
    manifest,
    cfg,
    items,
    rejects,
    card_count,
    *,
    staged_count=None,
    final_count=None,
):
    """Enforce Stage 2 completeness and integrity rules before snapshot approval."""
    errors = validate_source_identity(manifest, cfg)
    currency = manifest.get("currency")
    if currency not in SUPPORTED_CURRENCIES:
        errors.append(f"Unsupported currency: {currency!r}.")

    excluded_options, failed_listings = summarize_rejects(rejects)
    if failed_listings > 0:
        errors.append(f"{failed_listings} menu listing(s) failed parsing or lacked a usable price.")
    if not items:
        errors.append("Snapshot extracted zero valid menu listings.")

    seen_source_ids = set()
    seen_menu_item_ids = set()
    for idx, item in enumerate(items or ()):
        source_item_id = item.get("source_item_id")
        if not isinstance(source_item_id, str) or not source_item_id.strip():
            errors.append(f"Item at index {idx} is missing source_item_id.")
            continue
        if source_item_id in seen_source_ids:
            errors.append(f"Duplicate source_item_id in candidate set: {source_item_id}.")
        seen_source_ids.add(source_item_id)

        menu_item_id = item.get("menu_item_id") or deterministic_menu_item_id(
            cfg["id"], cfg["provider"], source_item_id
        )
        if menu_item_id in seen_menu_item_ids:
            errors.append(f"Duplicate menu_item_id in candidate set: {menu_item_id}.")
        seen_menu_item_ids.add(menu_item_id)

        raw_name = item.get("item_name")
        if not isinstance(raw_name, str) or not normalize_item_name(raw_name):
            errors.append(f"Item {source_item_id} is missing a usable item_name.")

        price = item.get("price_cents")
        if type(price) is not int or not 0 <= price <= INT64_MAX:
            errors.append(f"Item {source_item_id} has invalid price_cents: {price!r}.")

        price_kind = item.get("price_kind", "displayed")
        if price_kind not in VALID_PRICE_KINDS:
            errors.append(f"Item {source_item_id} has invalid price_kind: {price_kind!r}.")

    dedup_count = len(items or ())
    if staged_count is not None and staged_count != dedup_count:
        errors.append(f"Staged count {staged_count} does not match deduplicated count {dedup_count}.")
    if final_count is not None and final_count != dedup_count:
        errors.append(f"Final count {final_count} does not match deduplicated count {dedup_count}.")

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "detected_count": card_count,
        "deduplicated_count": dedup_count,
        "excluded_option_count": excluded_options,
        "failed_listing_count": failed_listings,
        "staged_count": staged_count if staged_count is not None else dedup_count,
        "final_count": final_count if final_count is not None else dedup_count,
    }


def raise_if_invalid(report):
    """Raise a clear ValueError when candidate snapshot validation fails."""
    if not report.get("passed"):
        raise ValueError("; ".join(report.get("errors") or ["Snapshot validation failed."]))
