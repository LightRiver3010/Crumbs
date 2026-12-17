"""Restaurant-wide menus with conservative, explicit cross-platform matching."""
from collections import defaultdict
import json
import re
import unicodedata

from shared.paths import ROOT

PROVIDERS = {"ubereats": "Uber Eats", "doordash": "DoorDash"}


def restaurants(sources):
    grouped = {}
    for source in sources:
        grouped.setdefault(source["restaurant_id"], []).append(source)
    return grouped


def restaurant_label(sources):
    location = sources[0]["restaurant_id"].rsplit("-", 1)[-1].title()
    name = re.sub(r"\s+", " ", sources[0]["expected_heading"]).strip()
    return name if name.casefold().endswith(location.casefold()) else f'{name} · {location}'


def name_key(name):
    # Keep size, count and punctuation: no fuzzy matching or size guessing.
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name or "")).strip().casefold()


def row_name(row):
    """Return the display item name from either v2 (`observed_name`) or v1 (`item_name`) rows."""
    if not row:
        return ""
    return row.get("observed_name") or row.get("item_name") or ""


def row_normalized_name(row):
    """Return canonical NFKC + whitespace + casefold normalized name for a listing row."""
    if not row:
        return ""
    pre_normalized = row.get("normalized_name")
    return name_key(pre_normalized if pre_normalized else row_name(row))


def has_unverified_options(row):
    """Return True when a price is a starting-at base price or has unverified options."""
    if not row:
        return False
    if row.get("variant"):
        return True
    price_kind = row.get("price_kind")
    if price_kind is not None and price_kind != "displayed":
        return True
    options_meta = str(row.get("options_metadata") or "").strip().casefold()
    return bool(options_meta and options_meta not in ("none", "exact"))


def index_provider_items(rows):
    """Index one provider snapshot's rows by `normalized_name`, separating unique vs ambiguous."""
    by_name = defaultdict(list)
    unnamed = []
    for original in rows or []:
        row = dict(original)
        key = row_normalized_name(row)
        if key:
            by_name[key].append(row)
        else:
            unnamed.append(row)
    unique = {}
    ambiguous = {}
    for key, listings in by_name.items():
        if len(listings) == 1:
            unique[key] = listings[0]
        else:
            ambiguous[key] = listings
    return {"by_name": dict(by_name), "unique": unique, "ambiguous": ambiguous, "unnamed": unnamed}


def valid_price(row):
    return row is not None and type(row.get("price_cents")) is int and row["price_cents"] >= 0 and row.get("currency") == "USD"


def comparable(entries):
    return (all(valid_price(entries.get(provider)) and not has_unverified_options(entries.get(provider))
                for provider in PROVIDERS)
            and len({entries[p].get("fulfillment_mode", "DELIVERY") for p in PROVIDERS}) == 1)


def restaurant_items(sources, menus):
    """Curated IDs first; then unique identical names within this restaurant only.

    Every remaining listing is retained separately. Ambiguous duplicates and
    starting prices never receive savings claims.
    """
    if not sources:
        return []
    rows = defaultdict(list)
    for source in sources:
        for original in menus.get(source["id"], []):
            row = dict(original)
            row.setdefault("fulfillment_mode", source.get("fulfillment_mode", "DELIVERY"))
            rows[source["provider"]].append(row)
    result = []
    groups = defaultdict(lambda: defaultdict(list))
    unnamed = []
    for provider, listings in rows.items():
        for row in listings:
            key = row_normalized_name(row)
            if key:
                groups[key][provider].append(row)
            else:
                unnamed.append((provider, row))
    for key, platforms in groups.items():
        if all(len(platforms.get(p, [])) == 1 for p in PROVIDERS):
            entries = {p: platforms[p][0] for p in PROVIDERS}
            display_name = row_name(entries["ubereats"]) or row_name(entries["doordash"])
            category = (
                entries["ubereats"].get("category")
                or entries["doordash"].get("category")
                or "Other menu items"
            )
            result.append({
                "name": display_name,
                "normalized_name": key,
                "category": category,
                "entries": entries,
                "basis": "Exact listed name; options unverified",
                "comparable": comparable(entries),
            })
        else:
            for provider, listings in platforms.items():
                basis = (
                    "Ambiguous duplicate item name in provider menu"
                    if len(listings) > 1
                    else "No unique matching listing"
                )
                for row in listings:
                    result.append({
                        "name": row_name(row) or "Unnamed item",
                        "normalized_name": key,
                        "category": row.get("category") or "Other menu items",
                        "entries": {provider: row},
                        "basis": basis,
                        "comparable": False,
                    })
    for provider, row in unnamed:
        result.append({
            "name": "Unnamed item",
            "normalized_name": "",
            "category": row.get("category") or "Other menu items",
            "entries": {provider: row},
            "basis": "No unique matching listing",
            "comparable": False,
        })
    return sorted(result, key=lambda item: (not item["comparable"], name_key(item["name"])))


def price_label(row):
    if not valid_price(row):
        return "Unavailable"
    return f'${row["price_cents"]/100:.2f}' + ("+" if has_unverified_options(row) else "")


def table_rows(items):
    output = []
    for item in items:
        entries = item["entries"]
        difference = "Not comparable"
        if item["comparable"]:
            uber, door = (entries[p]["price_cents"] for p in PROVIDERS)
            difference = ("Same price" if uber == door else
                          f'{"Uber Eats" if uber < door else "DoorDash"} saves ${abs(uber-door)/100:.2f}')
        notes = item["basis"]
        if any(has_unverified_options(row) for row in entries.values()):
            notes += "; starting price/options unverified"
        output.append({"Item": item["name"],
                       **{label: price_label(entries.get(p)) for p, label in PROVIDERS.items()},
                       "Comparison": difference, "Details": notes})
    return output
