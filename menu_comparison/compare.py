"""Unique normalized-name item comparisons; no fuzzy matching or assumed in-store prices."""
from datetime import timezone
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from zoneinfo import ZoneInfo

from menu_comparison.restaurant import (
    has_unverified_options,
    index_provider_items,
    name_key,
    row_name,
    row_normalized_name,
    valid_price,
)

PROVIDERS = {"ubereats": "Uber Eats Menu Price", "doordash": "DoorDash Menu Price"}


def _select_provider_row(match, provider, menu_rows):
    """Select one unambiguous USD non-starting listing for `provider`."""
    indexed = index_provider_items(menu_rows)
    if isinstance(match, dict) and "sources" in match:
        target = match["sources"][provider]
        candidates = [r for r in menu_rows if r.get("source_item_id") == target["item_id"]]
        row = candidates[0] if len(candidates) == 1 else None
        if row is None or row_name(row) != target.get("expected_name"):
            return None
        norm = row_normalized_name(row)
        if not norm or norm not in indexed["unique"]:
            return None
    else:
        target_name = match if isinstance(match, str) else (match.get("normalized_name") or match.get("name") or "")
        norm = name_key(target_name)
        row = indexed["unique"].get(norm) if norm else None
    if row is None or not valid_price(row) or has_unverified_options(row):
        return None
    return row


def comparison_rows(match, menus):
    """Compare one item cleanly across Uber Eats and DoorDash without ambiguous duplicates."""
    result = []
    for provider, label in PROVIDERS.items():
        row = _select_provider_row(match, provider, menus.get(provider, []))
        result.append({"source": label, "price_cents": row["price_cents"] if row is not None else None})
    prices = [r["price_cents"] for r in result if r["price_cents"] is not None]
    for row in result:
        price = row["price_cents"]
        row["price"] = "Unavailable" if price is None else f"${price/100:.2f}"
        if price is None or len(prices) < 2:
            row["difference"] = "Not comparable"
        elif len(set(prices)) == 1:
            row["difference"] = "Same price"
        elif price == min(prices):
            row["difference"] = "Lowest price"
        else:
            difference = price - min(prices)
            pct = (Decimal(difference) * 100 / Decimal(min(prices))).quantize(Decimal("1"), rounding=ROUND_HALF_UP) if min(prices) > 0 else None
            row["difference"] = f"+${difference/100:.2f}" + (f" (+{pct}%)" if pct is not None else "")
    return result


def last_scraped(menus):
    # One honest timestamp: freshness is limited by the older platform snapshot.
    if any(not menus.get(p) for p in PROVIDERS):
        return None
    timestamps = {
        p: [r["observed_at"] for r in menus[p] if r.get("observed_at") is not None]
        for p in PROVIDERS
    }
    if any(not timestamps[p] for p in PROVIDERS):
        return None
    return min(min(timestamps[p]) for p in PROVIDERS)


def timestamp_label(value):
    if value.tzinfo is None:
        value=value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo("America/New_York")).strftime("%b %d, %Y at %I:%M %p %Z")


def render_table(item_name, rows):
    body = ""
    for r in rows:
        diff_str = r.get("difference", "")
        is_cheaper = r.get("is_cheaper", False) or diff_str.startswith("−") or diff_str.startswith("-") or diff_str == "Lowest price"
        is_higher = r.get("diff_val", 0) > 0 or diff_str.startswith("+")
        row_class = ' class="cheaper-row"' if is_cheaper else ""
        diff_class = ' class="diff-cheaper"' if is_cheaper else (' class="diff-higher"' if is_higher else "")
        body += f'<tr{row_class}><th scope="row">{escape(r["source"])}</th><td>{escape(r["price"])}</td><td{diff_class}>{escape(r["difference"])}</td></tr>'

    css = (
        '<style>\n'
        '.menu-price-card {border:1px solid #ddd;border-radius:16px;overflow:hidden;width:100%;color:var(--text-color,#222);}\n'
        '.menu-price-card table {width:100%;border-collapse:collapse;table-layout:fixed;font-family:inherit;font-size:1rem;}\n'
        '.menu-price-card th,.menu-price-card td {padding:14px 12px;text-align:left;vertical-align:middle;overflow-wrap:anywhere;border-bottom:1px solid #ddd;border-right:1px solid #ddd;}\n'
        '.menu-price-card thead {background:rgba(128,128,128,.17);}\n'
        '.menu-price-card tbody th {font-weight:500;}\n'
        '.menu-price-card td:last-child {font-weight:600;}\n'
        '.menu-price-card tr:last-child td,.menu-price-card tr:last-child th {border-bottom:0;}\n'
        '.menu-price-card th:last-child,.menu-price-card td:last-child {border-right:0;}\n'
        '.menu-price-card tr.cheaper-row {background-color:#e7f3eb;}\n'
        '.menu-price-card tr.cheaper-row th,.menu-price-card tr.cheaper-row td {color:#287c58;font-weight:700;}\n'
        '.menu-price-card td.diff-cheaper {color:#287c58;font-weight:700;}\n'
        '.menu-price-card td.diff-higher {color:#b8324b;font-weight:600;}\n'
        '@media(max-width:480px){.menu-price-card table {font-size:.82rem}.menu-price-card th,.menu-price-card td {padding:10px 7px;}}\n'
        '</style>'
    )
    return css + f'<div class="menu-price-card"><table aria-label="Menu price comparison"><colgroup><col style="width:34%"><col style="width:30%"><col style="width:36%"></colgroup><thead><tr><th scope="col">Source</th><th scope="col">{escape(item_name)}</th><th scope="col">Difference</th></tr></thead><tbody>{body}</tbody></table></div>'
