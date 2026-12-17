from datetime import date, datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

from streamlit.testing.v1 import AppTest

from menu_comparison.history import ESTIMATED_LABEL, SAME_DAY_LABEL
from menu_comparison.receipt_comparison import (
    CALCULATION_VERSION,
    cache_comparison_results,
    compare_orders_historically,
)
from shared.paths import ROOT


def _hist_entry(
    order_id,
    ue_items,
    dd_items,
    *,
    ue_date="2026-11-18",
    dd_date="2026-11-18",
    ue_gap=0,
    dd_gap=0,
    ue_future=False,
    dd_future=False,
):
    ue_label = SAME_DAY_LABEL if ue_gap == 0 else ESTIMATED_LABEL
    dd_label = SAME_DAY_LABEL if dd_gap == 0 else ESTIMATED_LABEL
    summary = SAME_DAY_LABEL if ue_gap == 0 and dd_gap == 0 else ESTIMATED_LABEL
    return {
        order_id: {
            "order_id": order_id,
            "eligible": True,
            "reason": None,
            "order_date": date(2026, 11, 18),
            "order_at": None,
            "freshness_summary": summary,
            "providers": {
                "ubereats": {
                    "snapshot_id": "snap-ue-1",
                    "observed_at": datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc),
                    "observed_date_ny": ue_date,
                    "day_gap": ue_gap,
                    "abs_day_gap": abs(ue_gap),
                    "is_future": ue_future,
                    "freshness_label": ue_label,
                    "items": ue_items,
                },
                "doordash": {
                    "snapshot_id": "snap-dd-1",
                    "observed_at": datetime(2026, 11, 18, 17, 5, tzinfo=timezone.utc),
                    "observed_date_ny": dd_date,
                    "day_gap": dd_gap,
                    "abs_day_gap": abs(dd_gap),
                    "is_future": dd_future,
                    "freshness_label": dd_label,
                    "items": dd_items,
                },
            },
        }
    }


class Stage7ReceiptComparisonTests(unittest.TestCase):
    def test_milestone1_historical_actual_paid_savings_excludes_delivery_fee(self):
        ue_items = [
            {"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Fries", "normalized_name": "fries", "price_cents": 600, "currency": "USD", "price_kind": "displayed"},
        ]
        dd_items = [
            {"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Fries", "normalized_name": "fries", "price_cents": 400, "currency": "USD", "price_kind": "displayed"},
        ]
        order = {
            "order_id": "ord-1",
            "restaurant_id": "primo-too-amherst",
            "restaurant": "Primo too Amherst",
            "provider": "ubereats",
            "order_date": date(2026, 11, 18),
            "currency": "USD",
            "total_cents": 3200,  # includes $3.00 fee excluded from savings
            "input_version": "v-ord-1",
            "items": [
                {"line_number": 1, "original_name": "Burger", "normalized_name": "burger", "quantity": 2, "receipt_amount_cents": 2400, "amount_basis": "line"},
                {"line_number": 2, "original_name": "Fries", "normalized_name": "fries", "quantity": 1, "receipt_amount_cents": 500, "amount_basis": "unit"},
            ],
        }
        report = compare_orders_historically(
            [order],
            historical_menus=_hist_entry("ord-1", ue_items, dd_items),
            sources=[],
        )
        self.assertEqual(report["comparable_orders"], 1)
        self.assertEqual(report["comparable_lines"], 2)
        self.assertEqual(report["excluded_lines"], 0)
        self.assertFalse(report["has_partial_coverage"])
        self.assertEqual(report["actual_compared_cents"], 2900)
        self.assertEqual(report["cheapest_split_cents"], 2400)
        self.assertEqual(report["savings_cents"], 500)

    def test_negative_savings_preserved_and_flagged_without_clamping(self):
        ue_items = [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"}]
        dd_items = [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"}]
        order = {
            "order_id": "ord-neg",
            "restaurant_id": "primo-too-amherst",
            "provider": "doordash",
            "order_date": date(2026, 11, 18),
            "currency": "USD",
            "total_cents": 2100,
            "items": [
                {"line_number": 1, "original_name": "Burger", "quantity": 2, "receipt_amount_cents": 900, "amount_basis": "unit"},
            ],
        }
        report = compare_orders_historically([order], historical_menus=_hist_entry("ord-neg", ue_items, dd_items), sources=[])
        self.assertEqual(report["actual_compared_cents"], 1800)
        self.assertEqual(report["cheapest_split_cents"], 2000)
        self.assertEqual(report["savings_cents"], -200)
        self.assertTrue(any(f["code"] == "negative_savings" for f in report["red_flags"]))

    def test_partial_coverage_exclusions_and_no_silent_guessing(self):
        ue_items = [
            {"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Bowl", "normalized_name": "bowl", "price_cents": 1200, "currency": "USD", "price_kind": "starting_price", "options_metadata": "options_unverified"},
            {"observed_name": "Taco", "normalized_name": "taco", "price_cents": 400, "currency": "USD", "price_kind": "displayed"},
        ]
        dd_items = [
            {"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Bowl", "normalized_name": "bowl", "price_cents": 1200, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Taco", "normalized_name": "taco", "price_cents": 400, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Taco", "normalized_name": "taco", "price_cents": 550, "currency": "USD", "price_kind": "displayed"},
        ]
        order = {
            "order_id": "ord-partial",
            "restaurant_id": "primo-too-amherst",
            "provider": "ubereats",
            "order_date": date(2026, 11, 18),
            "currency": "USD",
            "items": [
                {"line_number": 1, "original_name": "Burger", "quantity": 1, "receipt_amount_cents": 1200, "amount_basis": "line"},
                {"line_number": 2, "original_name": "Burger (Special)", "quantity": 1, "receipt_amount_cents": 1200, "amount_basis": "line"},
                {"line_number": 3, "original_name": "Bowl", "quantity": 1, "receipt_amount_cents": 1200, "amount_basis": "line"},
                {"line_number": 4, "original_name": "Taco", "quantity": 1, "receipt_amount_cents": 400, "amount_basis": "line"},
                {"line_number": 5, "original_name": "Burger", "quantity": None, "receipt_amount_cents": 1000, "amount_basis": "line"},
                {"line_number": 6, "original_name": "Burger", "quantity": 1, "receipt_amount_cents": 1000, "amount_basis": "unknown"},
            ],
        }
        report = compare_orders_historically(
            [order],
            historical_menus=_hist_entry("ord-partial", ue_items, dd_items, dd_date="2026-11-26", dd_gap=8, dd_future=True),
            sources=[],
        )
        self.assertTrue(report["has_partial_coverage"])
        self.assertEqual(report["comparable_lines"], 1)
        self.assertEqual(report["excluded_lines"], 5)
        self.assertEqual(report["savings_cents"], 200)
        self.assertEqual(
            report["exclusion_summary"],
            {
                "missing_on_both_menus": 1,
                "starting_price_unverified_options": 1,
                "ambiguous_menu_name": 1,
                "missing_quantity": 1,
                "unknown_amount_basis": 1,
            },
        )
        codes = {f["code"] for f in report["red_flags"]}
        self.assertIn("partial_coverage", codes)
        self.assertIn("future_snapshot_used", codes)

    def test_missing_provider_or_substring_restaurant_stays_excluded(self):
        orders = [
            {
                "order_id": "no-prov",
                "restaurant_id": "primo-too-amherst",
                "provider": None,
                "order_date": date(2026, 11, 18),
                "items": [{"original_name": "Burger", "quantity": 1, "receipt_amount_cents": 1000, "amount_basis": "line"}],
            },
            {
                "order_id": "substr-rest",
                "restaurant": "Primo",  # must not substring-match primo-too-amherst
                "provider": "ubereats",
                "order_date": date(2026, 11, 18),
                "items": [{"original_name": "Burger", "quantity": 1, "receipt_amount_cents": 1000, "amount_basis": "line"}],
            },
        ]
        report = compare_orders_historically(orders, historical_menus={})
        self.assertEqual(report["comparable_lines"], 0)
        self.assertEqual(report["order_results"][0]["order_blocker"], "missing_provider")
        self.assertEqual(report["order_results"][1]["order_blocker"], "missing_restaurant_id")

    def test_cache_comparison_results_writes_transactional_payload(self):
        order = {
            "order_id": "ord-cache",
            "restaurant_id": "primo-too-amherst",
            "provider": "ubereats",
            "order_date": date(2026, 11, 18),
            "currency": "USD",
            "input_version": "ver-123",
            "items": [{"original_name": "Burger", "quantity": 1, "receipt_amount_cents": 1200, "amount_basis": "line"}],
        }
        hist = _hist_entry(
            "ord-cache",
            [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"}],
            [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"}],
        )
        client = Mock()
        client.query.return_value.result.return_value = []
        report = compare_orders_historically([order], historical_menus=hist, persist_cache=True, client=client, dataset="crumbs_v2_dev")
        self.assertEqual(report["savings_cents"], 200)
        client.query.assert_called_once()
        sql = client.query.call_args.args[0]
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("`hackumass26.crumbs_v2_dev.comparison_results`", sql)
        params = {p.name: getattr(p, "value", getattr(p, "values", None)) for p in client.query.call_args.kwargs["job_config"].query_parameters}
        self.assertEqual(params["calc_version"], CALCULATION_VERSION)
        rows = json.loads(params["rows"])
        self.assertEqual(rows[0]["savings_cents"], 200)
        self.assertEqual(rows[0]["input_version"], "ver-123")

    def test_ui_renders_historical_comparison_coverage_and_red_flags(self):
        app = AppTest.from_file(str(ROOT / "frontend/app.py"))
        app.session_state["active_tab"] = "Receipt insights"
        app.session_state["ordering_habit"] = "Yes"
        app.session_state["saved_orders"] = [
            {
                "order_id": "ord-ui",
                "restaurant_id": "primo-too-amherst",
                "restaurant": "Primo too Amherst",
                "provider": "ubereats",
                "order_date": date(2026, 11, 18),
                "currency": "USD",
                "total_cents": 3200,
                "items": [
                    {"line_number": 1, "name": "Burger", "original_name": "Burger", "quantity": 2, "receipt_amount_cents": 2400, "amount_basis": "line"},
                    {"line_number": 2, "name": "Unmatched", "original_name": "Unmatched", "quantity": None, "receipt_amount_cents": 500, "amount_basis": "unknown"},
                ],
            }
        ]
        hist = _hist_entry(
            "ord-ui",
            [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"}],
            [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"}],
            dd_date="2026-11-28",
            dd_gap=10,
            dd_future=True,
        )
        with patch("frontend.landing.get_catalog", return_value={}), patch(
            "frontend.receipt_savings.load_catalog", return_value={}
        ), patch("menu_comparison.receipt_comparison.get_historical_menus", return_value=hist):
            app.run(timeout=30)
            self.assertFalse(app.exception)
            self.assertTrue(any(m.value == "$4.00" for m in app.metric))
            self.assertTrue(any("1 of 2 receipt lines" in c.value for c in app.caption))
            self.assertTrue(any("AFTER your order date" in w.value for w in app.warning))


if __name__ == "__main__":
    unittest.main()
