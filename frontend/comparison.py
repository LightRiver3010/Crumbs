"""Mobile-friendly Primo Too price comparison; browsing never scrapes."""
import streamlit as st

from frontend.theme import section_header
from menu_comparison.catalog import configured_sources
from menu_comparison.compare import comparison_rows, last_scraped, render_table, timestamp_label
from menu_comparison.repository import get_latest_menus
from menu_comparison.restaurant import restaurant_items
import shared.settings as settings

COMPARISON_CACHE_VERSION = "stage5-v2"


@st.cache_data(ttl=900, show_spinner=False)
def _load_menus_scoped(backend_scope, cache_version=COMPARISON_CACHE_VERSION):
    return get_latest_menus()


def load_menus(backend_scope=None):
    scope = backend_scope if backend_scope is not None else (
        settings.BACKEND_VERSION,
        settings.active_dataset("raw"),
    )
    return _load_menus_scoped(scope, COMPARISON_CACHE_VERSION)


load_menus.clear = _load_menus_scoped.clear


def render():
    section_header("SAVE A CRUMB", "Compare menu prices", "Find a small price win before you place your next order.")
    st.selectbox("Restaurant", ["Primo Too - Amherst"], key="comparison_restaurant")
    if st.button("Refresh saved prices", help="Reload BigQuery data; this does not scrape either website.", use_container_width=True, type="primary"):
        load_menus.clear()
    try:
        with st.spinner("Loading saved menu prices..."):
            menus = load_menus()
    except Exception:
        st.error("Saved prices could not be loaded. Check Google Cloud access and try again.")
        return
    primo_sources = [
        source
        for source in configured_sources()
        if source.get("restaurant_id") == "primo-too-amherst"
        and source.get("provider") in ("ubereats", "doordash")
        and source.get("fulfillment_mode", "DELIVERY") == "DELIVERY"
    ]
    catalog_menus = {source["id"]: menus.get(source["provider"], []) for source in primo_sources}
    items = restaurant_items(primo_sources, catalog_menus)
    if not items:
        st.info("No saved menu items found yet.")
        return
    categories = ["All"] + sorted({item["category"] for item in items})
    category = st.selectbox("Category", categories, key="comparison_category")
    available = [item for item in items if category == "All" or item["category"] == category]
    if not available:
        st.info("No items are available in this category.")
        return
    selected = st.selectbox("Meal", available, format_func=lambda item: item["name"], key="comparison_meal")
    timestamp = last_scraped(menus)
    if timestamp:
        st.caption("Last scraped: " + timestamp_label(timestamp) + " (oldest of the two source snapshots).")
    else:
        st.caption("Last scraped: waiting for both source snapshots.")
    rows = comparison_rows(selected, menus)
    st.html(render_table(selected["name"], rows))
    st.caption("Menu prices only. Delivery fees, service fees, taxes, tips, promotions and paid customizations are excluded. No in-store price is available.")
    if any(r["price_cents"] is None for r in rows):
        st.info("This item is unavailable for side-by-side comparison in the latest snapshot (missing on one platform, ambiguous name, or starting-at price).")
    st.caption("Matches use exact normalized item names across both menus. Optional choices and current checkout availability are not verified.")
    with st.expander("View original listings"):
        for source in primo_sources:
            st.link_button("Uber Eats" if source["provider"] == "ubereats" else "DoorDash", source["url"])
