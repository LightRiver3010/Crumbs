"""Read current Primo Too menus by delegating to the catalog reader."""
from menu_comparison.catalog import configured_sources, get_catalog


def get_latest_menus(*, backend_version=None, dataset=None, raw_dataset=None, project=None, client=None):
    """Read the latest approved snapshot per Primo Too provider via `get_catalog`."""
    sources = [
        source
        for source in configured_sources()
        if source.get("restaurant_id") == "primo-too-amherst"
        and source.get("provider") in ("ubereats", "doordash")
        and source.get("fulfillment_mode", "DELIVERY") == "DELIVERY"
    ]
    catalog = get_catalog(
        sources,
        backend_version=backend_version,
        dataset=dataset,
        raw_dataset=raw_dataset,
        project=project,
        client=client,
    )
    return {source["provider"]: catalog.get(source["id"], []) for source in sources}
