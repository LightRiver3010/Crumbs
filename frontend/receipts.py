"""Multi-image receipt review and personal savings MVP."""
import hashlib
import logging
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from receipt_extraction.dates import resolve_missing_years
from receipt_extraction.gemini_client import extraction_error_message
import streamlit as st
from receipt_extraction.pipeline import prepare
from receipt_extraction.schemas import Extraction, Item, Order
from receipt_extraction.repository import (
    ProviderReferenceCollisionError,
    configured_restaurant_options,
    match_configured_restaurant_id,
    read_orders,
    record_upload_extraction,
    save,
    update_order,
)
from frontend.receipt_savings import render as render_insights
from frontend.theme import section_header
import shared.settings as settings

logger = logging.getLogger(__name__)


def remember_uploads():
    # Separate session storage survives file-uploader widget cleanup on tab switches.
    st.session_state.receipt_uploads=list(st.session_state.get("receipt_upload_widget",[]))


def _show_extraction_status(upload_name, message):
    st.info(f"We couldn't finish reading {upload_name}. {message}")


def _format_item_summary(item):
    qty = f"×{item.quantity}" if item.quantity is not None else "×?"
    if item.price_cents is not None:
        price = f" (${item.price_cents / 100:,.2f} {item.amount_basis})"
    else:
        price = " (price unresolved)"
    return f"{item.name} {qty}{price}"


def _format_order_timing(order):
    if order.order_at is not None:
        return f"{order.order_at.isoformat()} (timestamp)"
    if order.order_date is not None:
        precision = order.date_precision or "date"
        return f"{order.order_date.isoformat()} ({precision})"
    if order.order_date_text:
        return f"{order.order_date_text} (unknown precision)"
    return "Unknown (unknown precision)"


def _parse_optional_int(raw):
    text = (raw or "").strip()
    if not text:
        return None
    return int(text)


def _parse_optional_cents(raw):
    text = (raw or "").strip().lstrip("$").replace(",", "")
    if not text:
        return None
    try:
        dollars = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid monetary amount: {raw!r}") from exc
    if dollars < 0:
        raise ValueError("Monetary amounts cannot be negative.")
    return int((dollars * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _format_cents_input(cents):
    return "" if cents is None else f"{Decimal(cents) / 100:.2f}"


def _order_summary(extraction):
    return [{
        "Restaurant": order.restaurant or "Unknown",
        "Provider": order.provider or "Unresolved",
        "Date": _format_order_timing(order),
        "Total": f"${order.total_cents / 100:,.2f}" if order.total_cents is not None else "Unknown",
        "Items": ", ".join(_format_item_summary(item) for item in order.items) or "No visible items",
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
    if any(
        item.quantity is None or item.amount_basis == "unknown" or item.price_cents is None
        for _, _, _, extraction in reviewed
        for order in extraction.orders
        for item in order.items
    ):
        st.caption("Items marked with `×?` or `unknown` basis keep missing quantities/amounts unresolved (`NULL`) until confirmed.")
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
                        upload_key, raw_uri, extraction = prepare(upload.getvalue(), st.session_state.session_id)
                        st.session_state.receipt_drafts[key] = (upload_key, raw_uri, extraction)
                        if settings.BACKEND_VERSION == "v2":
                            try:
                                record_upload_extraction(
                                    st.session_state.session_id,
                                    upload_key,
                                    raw_uri,
                                    status="unconfirmed",
                                    payload=extraction.model_dump_json(),
                                )
                            except Exception:
                                pass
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
        render_saved_order_editor(orders)
    st.caption("Insights cover confirmed uploads in this browser session. Reloading can start a new session. Population benchmarks are deferred.")


def render_saved_order_editor(orders):
    """Allow atomic in-place edits preserving `order_id` without creating duplicate versions."""
    with st.expander("Correct a saved order"):
        if not orders:
            st.info("No saved orders available to edit.")
            return
        labels = {
            order["order_id"]: (
                f"{order.get('restaurant') or 'Unknown'} — "
                f"{order.get('order_date') or order.get('order_date_text') or 'Unknown date'} "
                f"({order.get('provider') or 'provider unresolved'})"
            )
            for order in orders
            if order.get("order_id")
        }
        order_ids = list(labels)
        if not order_ids:
            return
        selected_id = st.selectbox(
            "Saved order to edit",
            order_ids,
            format_func=lambda oid: labels[oid],
            key="edit_order_select",
        )
        current = next(o for o in orders if o.get("order_id") == selected_id)
        rest_options = configured_restaurant_options()
        rid_choices = [""] + sorted(rest_options)
        current_rid = current.get("restaurant_id") or match_configured_restaurant_id(current.get("restaurant")) or ""
        if current_rid not in rid_choices:
            current_rid = ""
        selected_rid = st.selectbox(
            "Matched restaurant",
            rid_choices,
            index=rid_choices.index(current_rid),
            format_func=lambda rid: rest_options[rid] if rid else "Unmatched (keep printed name only)",
            key=f"edit_rid_{selected_id}",
        )
        orig_rest = st.text_input(
            "Printed restaurant name",
            value=current.get("original_restaurant_text") or current.get("restaurant") or "",
            key=f"edit_rest_text_{selected_id}",
        )
        provider_choices = ["", "ubereats", "doordash"]
        cur_provider = (current.get("provider") or "").strip().lower()
        if cur_provider not in provider_choices:
            cur_provider = ""
        selected_provider = st.selectbox(
            "Delivery provider",
            provider_choices,
            index=provider_choices.index(cur_provider),
            format_func=lambda p: p or "Unresolved",
            key=f"edit_provider_{selected_id}",
        )
        prov_ref = st.text_input(
            "Provider order reference",
            value=current.get("provider_reference") or current.get("order_reference") or "",
            key=f"edit_ref_{selected_id}",
        )
        cur_date_val = current.get("order_date")
        date_str = st.text_input(
            "Order date (YYYY-MM-DD, blank keeps unknown)",
            value=cur_date_val.isoformat() if hasattr(cur_date_val, "isoformat") else (cur_date_val or ""),
            key=f"edit_date_{selected_id}",
        )
        cur_at_val = current.get("order_at")
        order_at_str = st.text_input(
            "Exact timestamp ISO-8601 (optional)",
            value=cur_at_val.isoformat() if hasattr(cur_at_val, "isoformat") else (cur_at_val or ""),
            key=f"edit_order_at_{selected_id}",
        )
        precision_choices = ["date", "timestamp", "unknown"]
        cur_prec = current.get("date_precision") or ("timestamp" if cur_at_val else ("date" if cur_date_val else "unknown"))
        if cur_prec not in precision_choices:
            cur_prec = "unknown"
        selected_precision = st.selectbox(
            "Date precision",
            precision_choices,
            index=precision_choices.index(cur_prec),
            key=f"edit_prec_{selected_id}",
        )
        total_str = st.text_input(
            "Order total ($ USD, blank keeps unknown)",
            value=_format_cents_input(current.get("total_cents")),
            key=f"edit_total_{selected_id}",
        )

        edited_items_spec = []
        current_items = current.get("items") or []
        for idx, item in enumerate(current_items):
            st.caption(f"Line {idx + 1}")
            i_name = st.text_input(
                "Item name",
                value=item.get("original_name") or item.get("name") or "",
                key=f"edit_item_name_{selected_id}_{idx}",
            )
            i_qty = st.text_input(
                "Quantity (blank keeps missing)",
                value="" if item.get("quantity") is None else str(item["quantity"]),
                key=f"edit_item_qty_{selected_id}_{idx}",
            )
            raw_amt = item.get("receipt_amount_cents")
            if raw_amt is None:
                raw_amt = item.get("price_cents")
            i_amt = st.text_input(
                "Printed line/unit amount ($)",
                value=_format_cents_input(raw_amt),
                key=f"edit_item_amt_{selected_id}_{idx}",
            )
            basis_choices = ["unknown", "line", "unit"]
            cur_basis = item.get("amount_basis") or "unknown"
            if cur_basis not in basis_choices:
                cur_basis = "unknown"
            i_basis = st.selectbox(
                "Amount basis",
                basis_choices,
                index=basis_choices.index(cur_basis),
                key=f"edit_item_basis_{selected_id}_{idx}",
            )
            edited_items_spec.append((i_name, i_qty, i_amt, i_basis, item))

        if st.button("Save order correction", key=f"save_edit_{selected_id}"):
            if settings.BACKEND_VERSION != "v2":
                st.info("In-place warehouse corrections require CRUMBS_BACKEND_VERSION=v2.")
                return
            try:
                parsed_date = date.fromisoformat(date_str.strip()) if date_str.strip() else None
                parsed_at = datetime.fromisoformat(order_at_str.strip().replace("Z", "+00:00")) if order_at_str.strip() else None
                parsed_total = _parse_optional_cents(total_str)
                updated_items = []
                for i_name, i_qty, i_amt, i_basis, orig_item in edited_items_spec:
                    clean_name = i_name.strip()
                    if not clean_name:
                        raise ValueError("Item names cannot be empty.")
                    qty_val = _parse_optional_int(i_qty)
                    if qty_val is not None and qty_val < 1:
                        raise ValueError("Item quantities must be at least 1 or blank.")
                    amt_cents = _parse_optional_cents(i_amt)
                    conf_unit = orig_item.get("confirmed_unit_cents")
                    conf_line = orig_item.get("confirmed_line_cents")
                    if i_basis == "unit" and amt_cents is not None:
                        conf_unit = amt_cents
                        conf_line = qty_val * amt_cents if qty_val is not None else None
                    elif i_basis == "line" and amt_cents is not None:
                        conf_line = amt_cents
                        conf_unit = None
                    else:
                        conf_unit = None
                        conf_line = None
                    updated_items.append(Item(
                        name=clean_name,
                        quantity=qty_val,
                        price_cents=amt_cents,
                        amount_basis=i_basis,
                        confirmed_unit_cents=conf_unit,
                        confirmed_line_cents=conf_line,
                    ))
                updated_order = Order(
                    restaurant=orig_rest.strip() or None,
                    restaurant_id=selected_rid or None,
                    provider=selected_provider or None,
                    order_reference=prov_ref.strip() or None,
                    order_date=parsed_date,
                    order_at=parsed_at,
                    date_precision=selected_precision,
                    order_date_text=current.get("order_date_text"),
                    total_cents=parsed_total,
                    currency=current.get("currency") or "USD",
                    items=updated_items,
                )
                update_order(st.session_state.session_id, selected_id, updated_order)
                st.session_state.saved_orders = read_orders(st.session_state.session_id)
                st.success("Order updated in place.")
            except ProviderReferenceCollisionError as exc:
                st.error(str(exc))
            except ValueError as exc:
                st.warning(str(exc))
            except Exception:
                st.error("We couldn't update that order right now. Please try again.")
