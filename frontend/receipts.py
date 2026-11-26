"""Multi-image receipt review and personal savings MVP."""
import hashlib
import logging
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from receipt_extraction.dates import resolve_missing_years
from receipt_extraction.gemini_client import extraction_error_message
import streamlit as st
from receipt_extraction.pipeline import prepare
from receipt_extraction.schemas import Extraction
from receipt_extraction.repository import save,read_orders
from frontend.receipt_savings import render as render_insights
from frontend.theme import section_header

logger = logging.getLogger(__name__)


def remember_uploads():
    # Separate session storage survives file-uploader widget cleanup on tab switches.
    st.session_state.receipt_uploads=list(st.session_state.get("receipt_upload_widget",[]))


def _show_extraction_status(upload_name, message):
    st.info(f"We couldn't finish reading {upload_name}. {message}")


def _order_summary(extraction):
    return [{
        "Restaurant": order.restaurant or "Unknown",
        "Date": order.order_date.isoformat() if order.order_date else order.order_date_text or "Unknown",
        "Total": f"${order.total_cents / 100:,.2f}" if order.total_cents is not None else "Unknown",
        "Items": ", ".join(
            f"{item.name} ×{item.quantity}" if item.quantity else item.name
            for item in order.items
        ) or "No visible items",
    } for order in extraction.orders]



def review_drafts(selected, drafts, year):
    """Resolve missing years without changing extraction data or upload identity."""
    reviewed = []
    for key, upload in selected.items():
        if key not in drafts:
            continue
        identifier, uri, extraction = drafts[key]
        result = extraction.model_copy(deep=True)
        for index, order in enumerate(result.orders):
            try:
                result.orders[index] = resolve_missing_years(Extraction(orders=[order]), year).orders[0]
            except ValueError:
                result.warnings.append(f"The date {order.order_date_text!r} is not valid in {year}; it remains unknown.")
        reviewed.append((upload.name, identifier, uri, result))
    return reviewed


def render_review(selected):
    year = datetime.now(ZoneInfo("America/New_York")).year
    reviewed = review_drafts(selected, st.session_state.receipt_drafts, year)
    if not reviewed:
        return
    st.subheader("Review your orders")
    st.caption(f"Orders from all selected screenshots are grouped by date. Dates without a year use {year}; dates with a year stay unchanged.")
    groups = {}
    warnings = []
    for name, identifier, uri, extraction in reviewed:
        warnings.extend(f"{name}: {warning}" for warning in extraction.warnings)
        for order, row in zip(extraction.orders, _order_summary(extraction)):
            row["Screenshot"] = name
            groups.setdefault(order.order_date, []).append(row)
    if warnings:
        with st.expander("Details to review"):
            for warning in warnings:
                st.caption(warning)
    if not groups:
        st.info("No orders were found in these screenshots. Try another image.")
        return
    for day in sorted(groups, key=lambda value: (value is None, -(value.toordinal()) if value else 0)):
        st.write("**" + (day.strftime("%B %d, %Y") if day else "Unknown date") + "**")
        st.dataframe(groups[day], hide_index=True, width="stretch")
    if None in groups:
        st.caption("Orders with unknown dates can still be saved, but won't contribute to weekday insights.")
    # Changing the reviewed batch requires a fresh confirmation.
    signature = hashlib.sha256(repr([(identifier, extraction.model_dump_json()) for _, identifier, _, extraction in reviewed]).encode()).hexdigest()
    checked = st.checkbox("I checked these extracted orders", key="confirm_batch_" + signature)
    if st.button("Save confirmed orders", disabled=not checked, key="save_batch_" + signature):
        failures = []
        saved = 0
        for name, identifier, uri, extraction in reviewed:
            if not extraction.orders:
                continue
            try:
                save(st.session_state.session_id, identifier, uri, extraction)
                saved += 1
                st.session_state.refresh_receipts = True
            except Exception:
                failures.append(name)
        if failures:
            st.info("We couldn't save orders from: " + ", ".join(failures) + ". Please try again. Successfully saved orders are retained.")
        elif saved:
            st.success("All reviewed orders have been saved.")


def render():
    section_header("COLLECT YOUR CRUMBS", "Your delivery orders", "Upload a few receipts to spot the small habits that add up.")
    st.write("More screenshots = more accurate data")
    st.caption("Upload complete, non-overlapping order histories where possible. Images go to S3 and Gemini; confirmed orders go to BigQuery.")
    st.session_state.setdefault("session_id",str(uuid.uuid4()))
    st.session_state.setdefault("receipt_drafts",{})
    st.file_uploader("Choose screenshots (up to 10 MB each)",type=["png","jpg","jpeg","webp","heic","heif","bmp","tif","tiff","gif"],accept_multiple_files=True,key="receipt_upload_widget",on_change=remember_uploads)
    uploads=st.session_state.get("receipt_uploads",[])
    if uploads:
        st.caption("Selected screenshots: "+", ".join(u.name for u in uploads))
    if uploads:
        selected={hashlib.sha256(u.getvalue()).hexdigest():u for u in uploads}
        if st.button("Extract orders", use_container_width=True, type="primary"):
            for key,upload in selected.items():
                if key in st.session_state.receipt_drafts: continue
                try:
                    with st.spinner("Reading "+upload.name+"..."):
                        st.session_state.receipt_drafts[key]=prepare(upload.getvalue(),st.session_state.session_id)
                except Exception as exc:
                    reference = uuid.uuid4().hex[:12]
                    cause = exc.__cause__ or exc
                    code = getattr(cause, "code", None)
                    logger.error(
                        "Receipt failure reference=%s stage=%s error_type=%s status=%s",
                        reference, getattr(exc, "stage", "unknown"),
                        type(cause).__name__, code if isinstance(code, int) else "unknown",
                    )
                    _show_extraction_status(upload.name, extraction_error_message(exc) + f" Reference: {reference}.")
        render_review(selected)
    if st.button("Refresh my summaries", use_container_width=True): st.session_state.refresh_receipts=True
    if st.session_state.pop("refresh_receipts",False):
        try: st.session_state.saved_orders=read_orders(st.session_state.session_id)
        except Exception: st.info("Your saved summaries are temporarily unavailable. Please try refreshing again.")
    orders=st.session_state.get("saved_orders",[])
    if orders:
        render_insights(orders)
    st.caption("Insights cover confirmed uploads in this browser session. Reloading can start a new session. Population benchmarks are deferred.")
