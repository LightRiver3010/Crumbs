"""Stable upload IDs, order IDs, line IDs, and semantic order version hashes."""
import hashlib
import json

from menu_comparison.restaurant import name_key
from receipt_extraction.schemas import Extraction, canonical_provider


def upload_id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def order_id(session_id, upload, index, order):
    # A visible provider reference can identify the same order across screenshots.
    provider_value = canonical_provider(order.provider) or (
        order.provider.strip().casefold() if isinstance(order.provider, str) and order.provider.strip() else None
    )
    reference_value = order.order_reference.strip() if isinstance(order.order_reference, str) and order.order_reference.strip() else None
    identity = f"ref:{provider_value}:{reference_value}" if provider_value and reference_value else f"upload:{upload}:{index}"
    return hashlib.sha256(f"{session_id}:{identity}".encode()).hexdigest()


def line_id(target_order_id: str, line_number: int) -> str:
    """Return a deterministic primary key for one line within an order."""
    return hashlib.sha256(f"{target_order_id}:{line_number}".encode()).hexdigest()


def order_input_version(order_record: dict) -> str:
    """Compute a deterministic hash over confirmed order and item values."""
    canonical = {
        "restaurant_id": order_record.get("restaurant_id"),
        "original_restaurant_text": order_record.get("original_restaurant_text"),
        "provider": order_record.get("provider"),
        "provider_reference": order_record.get("provider_reference"),
        "order_date": order_record.get("order_date"),
        "order_at": order_record.get("order_at"),
        "date_precision": order_record.get("date_precision"),
        "order_date_text": order_record.get("order_date_text"),
        "currency": order_record.get("currency"),
        "total_cents": order_record.get("total_cents"),
        "items": [
            {
                "line_number": item.get("line_number"),
                "original_name": item.get("original_name"),
                "normalized_name": item.get("normalized_name") or name_key(item.get("original_name") or ""),
                "quantity": item.get("quantity"),
                "receipt_amount_cents": item.get("receipt_amount_cents"),
                "amount_basis": item.get("amount_basis"),
                "confirmed_unit_cents": item.get("confirmed_unit_cents"),
                "confirmed_line_cents": item.get("confirmed_line_cents"),
            }
            for item in sorted(order_record.get("items", []), key=lambda x: x.get("line_number", 0))
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def remove_exact_duplicate_orders(extraction: Extraction) -> tuple[Extraction, int]:
    """Keep the first order when every extracted field matches exactly."""
    seen = set()
    unique = []
    removed = 0
    for order in extraction.orders:
        fingerprint = json.dumps(order.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        if fingerprint in seen:
            removed += 1
            continue
        seen.add(fingerprint)
        unique.append(order)
    if not removed:
        return extraction, 0
    return Extraction(
        orders=unique,
        warnings=[*extraction.warnings,
                  f"Removed {removed} exact duplicate order{'s' if removed != 1 else ''} before review."],
    ), removed
