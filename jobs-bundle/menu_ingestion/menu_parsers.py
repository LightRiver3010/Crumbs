"""Provider registry; extraction details live in separate adapters."""
from menu_ingestion.extract_ubereats import parse_menu
from menu_ingestion.extract_doordash import parse_menu as parse_doordash, store_id_from_url

PARSERS = {"ubereats": parse_menu, "doordash": parse_doordash}
VERSIONS = {"ubereats": "ubereats-dual-v5", "doordash": "doordash-flight-v2"}
TRANSFORM_VERSION = "v2"
WAIT_FOR = {"ubereats": 'a[href*="mod=quickView"]', "doordash": "h1"}
COVERAGE = {
    "ubereats": "Rendered cards only; full menu coverage is a project assumption, not verified",
    "doordash": "Embedded MenuPageItem records; full menu and variant coverage is a project assumption, not verified",
}
