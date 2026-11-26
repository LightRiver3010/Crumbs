"""Item slides with verified comparisons and a self-contained accessible carousel."""
from html import escape
from pathlib import Path

from menu_comparison.restaurant import restaurants, restaurant_items, restaurant_label

PROVIDERS = {"ubereats": "Uber Eats", "doordash": "DoorDash"}


def featured_items(sources, menus, max_items=15):
    # Separate into items with price differences and items with equal prices,
    # round-robin across restaurants, aiming for ~80% items with differences.
    diff_groups = []
    same_groups = []
    for restaurant_sources in restaurants(sources).values():
        r_name = restaurant_label(restaurant_sources)
        r_diff = []
        r_same = []
        for item in restaurant_items(restaurant_sources, menus):
            if not item["comparable"]:
                continue
            prices = [item["entries"][provider]["price_cents"] for provider in PROVIDERS if provider in item["entries"]]
            slide = {
                "name": item["name"],
                "restaurant": r_name,
                "prices": [{"label": label, "price_cents": item["entries"][provider]["price_cents"]}
                           for provider, label in PROVIDERS.items()],
                "note": item["basis"],
                "emoji": "\U0001f37d\ufe0f",
            }
            if len(prices) == 2 and prices[0] != prices[1]:
                r_diff.append(slide)
            else:
                r_same.append(slide)
        if r_diff:
            diff_groups.append(r_diff)
        if r_same:
            same_groups.append(r_same)

    # 1. Round-robin diff items across restaurants to maximize diversity
    diff_slides = []
    while any(diff_groups):
        for group in diff_groups:
            if group:
                diff_slides.append(group.pop(0))

    # 2. Round-robin same-price items across restaurants
    same_slides = []
    while any(same_groups):
        for group in same_groups:
            if group:
                same_slides.append(group.pop(0))

    # Target 80% with differences (e.g. 12 out of 15)
    target_diff = int(max_items * 0.8)
    selected_diff = diff_slides[:target_diff]
    remaining_needed = max_items - len(selected_diff)
    selected_same = same_slides[:remaining_needed]

    # If extra slots remain (e.g. fewer same items), fill with remaining diffs
    if len(selected_diff) + len(selected_same) < max_items and len(diff_slides) > len(selected_diff):
        extra = max_items - (len(selected_diff) + len(selected_same))
        selected_diff.extend(diff_slides[target_diff:target_diff + extra])

    # Interleave diff items and same items (approx 4 diffs to 1 same)
    combined = []
    d_i, s_i = 0, 0
    while d_i < len(selected_diff) or s_i < len(selected_same):
        for _ in range(4):
            if d_i < len(selected_diff):
                combined.append(selected_diff[d_i])
                d_i += 1
        if s_i < len(selected_same):
            combined.append(selected_same[s_i])
            s_i += 1

    # Spacing out: smooth out consecutive identical restaurants
    for i in range(1, len(combined)):
        if combined[i]["restaurant"] == combined[i - 1]["restaurant"]:
            for j in range(i + 1, len(combined)):
                if combined[j]["restaurant"] != combined[i - 1]["restaurant"]:
                    combined[i], combined[j] = combined[j], combined[i]
                    break

    return combined[:max_items]


def carousel_html(slides):
    cards = []
    for index, slide in enumerate(slides):
        valid = [row["price_cents"] for row in slide["prices"] if row["price_cents"] is not None]
        lines = ['<div class="price-row muted"><span>Direct delivery</span><span>Unavailable</span></div>']
        for row in slide["prices"]:
            price = row["price_cents"]
            tone, delta = "", ""
            if price is not None and len(valid) == 2:
                difference = price - (sum(valid) - price)
                tone = "higher" if difference > 0 else "lower" if difference < 0 else ""
                delta = (f'{"+" if difference > 0 else "−"}${abs(difference)/100:.2f} vs other app'
                         if difference else "Same price")
            amount = f"${price/100:.2f}" if price is not None else "Unavailable"
            lines.append(f'<div class="price-row {tone}"><span>{escape(row["label"])}</span>'
                         f'<div><strong>{amount}</strong><small>{delta}</small></div></div>')
        cards.append(f'<article class="slide" role="group" aria-roledescription="slide" aria-label="{index+1} of {len(slides)}">'
                     f'<div class="emoji" aria-hidden="true">{escape(slide["emoji"])}</div>'
                     f'<h2>{escape(slide["name"])}</h2><p class="restaurant">{escape(slide["restaurant"])}</p>'
                     + "".join(lines) + f'<p class="note">{escape(slide["note"])}</p></article>')
    dots = "".join(f'<button class="dot" aria-label="Show item {i+1}" data-index="{i}" aria-current="{str(i == 0).lower()}"></button>' for i in range(len(slides)))
    template = Path(__file__).with_name("item_carousel.html").read_text(encoding="utf-8")
    return template.replace("<!--CARDS-->", "".join(cards)).replace("<!--DOTS-->", dots)
