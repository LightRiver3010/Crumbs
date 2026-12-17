"""Non-secret defaults and validated warehouse isolation; credentials stay in .env or cloud login."""
import json
import os
import re
from dotenv import load_dotenv
from shared.paths import ROOT

load_dotenv(ROOT / ".env")
DEFAULTS = json.loads((ROOT / "config/sources.json").read_text(encoding="utf-8-sig"))["defaults"]

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]{1,128}$")
_LOCATION_RE = re.compile(r"^[A-Za-z0-9-]{2,32}$")
_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,29}$")
_PROTECTED_V1_DATASETS = frozenset({"raw", "receipts", "analytics", "benchmarks", "benchmark_staging"})


def validate_identifier(value, kind="identifier"):
    """Validate BigQuery dataset or table identifiers before SQL interpolation."""
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"Invalid BigQuery {kind}: expected [A-Za-z0-9_]+.")
    return value


def validate_project_id(value):
    """Validate GCP project IDs before SQL interpolation."""
    if not isinstance(value, str) or not _PROJECT_RE.fullmatch(value):
        raise ValueError("Invalid GCP project ID.")
    return value


PROJECT = validate_project_id(os.getenv("CRUMBS_GCP_PROJECT") or DEFAULTS["project"])
BUCKET = DEFAULTS["bucket"]
LOCATION = DEFAULTS["location"]

BACKEND_VERSION = (os.getenv("CRUMBS_BACKEND_VERSION") or "v1").strip().lower()
if BACKEND_VERSION not in ("v1", "v2"):
    raise ValueError("CRUMBS_BACKEND_VERSION must be 'v1' or 'v2'.")

RAW_DATASET = validate_identifier(os.getenv("CRUMBS_RAW_DATASET") or DEFAULTS.get("raw_dataset", "raw"), "dataset")
RECEIPTS_DATASET = validate_identifier(os.getenv("CRUMBS_RECEIPTS_DATASET") or DEFAULTS.get("receipts_dataset", "receipts"), "dataset")
ANALYTICS_DATASET = validate_identifier(os.getenv("CRUMBS_ANALYTICS_DATASET") or DEFAULTS.get("analytics_dataset", "analytics"), "dataset")
V2_DATASET = validate_identifier(os.getenv("CRUMBS_V2_DATASET") or DEFAULTS.get("v2_dataset", "crumbs_v2_dev"), "dataset")


def assert_dev_isolated(dataset):
    """Reject v2 dev operations that point at legacy production datasets."""
    clean = validate_identifier(dataset, "dataset")
    if clean.lower() in _PROTECTED_V1_DATASETS:
        raise ValueError(f"Refusing to target protected v1 dataset '{clean}' from isolated v2 path.")
    return clean


def active_dataset(role="v2", *, backend_version=None):
    """Return the validated dataset name for a storage role and backend version."""
    version = (backend_version or BACKEND_VERSION).strip().lower()
    if version == "v2":
        return V2_DATASET
    mapping = {
        "raw": RAW_DATASET,
        "receipts": RECEIPTS_DATASET,
        "analytics": ANALYTICS_DATASET,
        "v2": V2_DATASET,
    }
    if role not in mapping:
        raise ValueError(f"Unknown dataset role: {role}")
    return mapping[role]


def table_ref(table, *, dataset=None, project=None, role="v2", backend_version=None, quoted=True):
    """Build a validated BigQuery `project.dataset.table` reference."""
    proj = validate_project_id(project or PROJECT)
    ds = validate_identifier(dataset or active_dataset(role, backend_version=backend_version), "dataset")
    tbl = validate_identifier(table, "table")
    ref = f"{proj}.{ds}.{tbl}"
    return f"`{ref}`" if quoted else ref


def render_sql(path, *, project=None, dataset=None, location=None, dev_only=False):
    """Load a parameterized SQL file and substitute validated project/dataset/location identifiers."""
    proj = validate_project_id(project or PROJECT)
    ds = assert_dev_isolated(dataset or V2_DATASET) if dev_only else validate_identifier(dataset or V2_DATASET, "dataset")
    loc = location or LOCATION
    if not isinstance(loc, str) or not _LOCATION_RE.fullmatch(loc):
        raise ValueError("Invalid BigQuery location identifier.")
    text = path.read_text(encoding="utf-8")
    return (
        text.replace("{project}", proj)
        .replace("{dataset}", ds)
        .replace("{location}", loc)
    )


def secret(name):
    """Read a deployment secret from environment variables or Streamlit secrets."""
    value = os.getenv(name)
    if value:
        return value
    try:
        import streamlit as st
        value = st.secrets.get(name)
    except (ImportError, FileNotFoundError, KeyError):
        value = None
    return str(value) if value else None


MODEL = secret("GEMINI_MODEL") or "gemini-3.5-flash-lite"

