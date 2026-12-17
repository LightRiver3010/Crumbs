from datetime import date, datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

from streamlit.testing.v1 import AppTest

from receipt_extraction import analytics, gemini_client, repository
from receipt_extraction.dates import resolve_missing_years
from receipt_extraction.deduplication import order_id, order_input_version
from receipt_extraction.repository import (
    ProviderReferenceCollisionError,
    match_configured_restaurant_id,
)
from receipt_extraction.schemas import Extraction, Item, Order
from shared.paths import ROOT
import shared.settings as settings


class Stage6SchemasAndMatchingTests(unittest.TestCase):
    def test_item_amount_basis_and_missing_quantity_preserve_nulls(self):
        legacy = Item.model_validate({"name": "Burger", "price_cents": 1200})
        self.assertIsNone(legacy.quantity)
        self.assertEqual(legacy.amount_basis, "unknown")
        self.assertEqual(legacy.receipt_amount_cents, 1200)

        from_v2_row = Item.model_validate({
            "line_id": "line-1",
            "line_number": 1,
            "original_name": "Burger",
            "normalized_name": "burger",
            "quantity": 2,
            "receipt_amount_cents": 2400,
            "amount_basis": "line",
            "confirmed_line_cents": 2400,
        })
        self.assertEqual(from_v2_row.name, "Burger")
        self.assertEqual(from_v2_row.quantity, 2)
        self.assertEqual(from_v2_row.price_cents, 2400)
        self.assertEqual(from_v2_row.amount_basis, "line")

    def test_order_timestamp_syncs_ny_date_and_precision(self):
        # 2026-11-19 02:00 UTC is 2026-11-18 21:00 EST in America/New_York.
        order = Order(order_at=datetime(2026, 11, 19, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(order.order_date, date(2026, 11, 18))
        self.assertEqual(order.date_precision, "timestamp")

        ext = resolve_missing_years(Extraction(orders=[Order(order_date_text="Sep 19")]), 2026)
        self.assertEqual(ext.orders[0].order_date, date(2026, 9, 19))
        self.assertEqual(ext.orders[0].date_precision, "date")

    def test_gemini_api_schema_stays_clean_with_v2_fields(self):
        schema = gemini_client.api_schema()
        serialized = json.dumps(schema)
        self.assertNotIn("additionalProperties", serialized)
        self.assertEqual(Extraction.model_json_schema()["additionalProperties"], False)
        self.assertIn("amount_basis", serialized)
        self.assertIn("order_at", serialized)
        self.assertIn("date_precision", serialized)

    def test_restaurant_matching_never_uses_substring_or_parenthetical_stripping(self):
        self.assertEqual(match_configured_restaurant_id("Primo too Amherst"), "primo-too-amherst")
        self.assertEqual(match_configured_restaurant_id("primo too amherst"), "primo-too-amherst")
        self.assertIsNone(match_configured_restaurant_id("Primo"))
        self.assertIsNone(match_configured_restaurant_id("Primo too Amherst (Delivery)"))
        self.assertIsNone(match_configured_restaurant_id(""))


class Stage6RepositoryAndUiTests(unittest.TestCase):
    def test_save_v2_renders_atomic_transaction_and_semantic_hash(self):
        order = Order(
            restaurant="Primo too Amherst",
            provider="Uber Eats",
            order_reference="UE-9001",
            order_at=datetime(2026, 11, 18, 18, 10, tzinfo=timezone.utc),
            total_cents=3200,
            currency="USD",
            items=[
                Item(name="Burger", quantity=2, price_cents=2400, amount_basis="line", confirmed_line_cents=2400),
                Item(name="Fries", quantity=None, price_cents=500, amount_basis="unknown"),
            ],
        )
        client = Mock()
        client.query.return_value.result.return_value = []
        ids = repository.save(
            "sess-1",
            "upl-a",
            "s3://bucket/upl-a.png",
            Extraction(orders=[order]),
            backend_version="v2",
            dataset="crumbs_v2_dev",
            client=client,
        )
        self.assertEqual(len(ids), 1)
        sql, = client.query.call_args.args
        params = {p.name: p.value for p in client.query.call_args.kwargs["job_config"].query_parameters}
        self.assertIn("BEGIN TRANSACTION", sql)
        self.assertIn("`hackumass26.crumbs_v2_dev.fact_orders`", sql)
        self.assertIn("`hackumass26.crumbs_v2_dev.comparison_results`", sql)

        saved_orders = json.loads(params["orders"])
        saved_items = json.loads(params["items"])
        self.assertEqual(saved_orders[0]["restaurant_id"], "primo-too-amherst")
        self.assertEqual(saved_orders[0]["provider"], "ubereats")
        self.assertEqual(saved_orders[0]["date_precision"], "timestamp")
        self.assertTrue(saved_orders[0]["input_version"])
        self.assertEqual(saved_items[0]["amount_basis"], "line")
        self.assertEqual(saved_items[0]["normalized_name"], "burger")
        self.assertIsNone(saved_items[1]["quantity"])
        self.assertEqual(saved_items[1]["amount_basis"], "unknown")

    def test_update_order_preserves_order_id_and_checks_provider_reference_collision(self):
        client = Mock()
        client.query.return_value.result.side_effect = [[{"order_id": "other-order-id"}]]
        edited = Order(
            restaurant="Primo Too - Amherst",
            restaurant_id="primo-too-amherst",
            provider="doordash",
            order_reference="DD-555",
            order_date=date(2026, 11, 18),
            total_cents=2900,
            currency="USD",
        )
        with self.assertRaises(ProviderReferenceCollisionError):
            repository.update_order(
                "sess-1",
                "target-order-id",
                edited,
                backend_version="v2",
                dataset="crumbs_v2_dev",
                client=client,
            )
        # Collision pre-check ran without running UPDATE/DELETE.
        client.query.assert_called_once()
        self.assertIn("SELECT order_id", client.query.call_args.args[0])

        # Without collision, update runs transactionally with recomputed input_version.
        client2 = Mock()
        client2.query.return_value.result.side_effect = [[], []]
        updated = repository.update_order(
            "sess-1",
            "target-order-id",
            edited,
            backend_version="v2",
            dataset="crumbs_v2_dev",
            client=client2,
        )
        self.assertEqual(updated["order_id"], "target-order-id")
        self.assertEqual(client2.query.call_count, 2)
        update_sql = client2.query.call_args_list[1].args[0]
        self.assertIn("BEGIN TRANSACTION", update_sql)
        self.assertIn("UPDATE `hackumass26.crumbs_v2_dev.fact_orders`", update_sql)
        self.assertIn("DELETE FROM `hackumass26.crumbs_v2_dev.comparison_results`", update_sql)

    def test_delete_upload_checks_remaining_upload_orders_before_deleting_order(self):
        client = Mock()
        repository.delete_upload(
            "sess-1",
            "upl-a",
            backend_version="v2",
            dataset="crumbs_v2_dev",
            client=client,
        )
        sql = client.query.call_args.args[0]
        self.assertIn("upload_orders", sql)
        self.assertIn("order_id NOT IN", sql)

    def test_read_orders_v2_returns_legacy_compatible_and_v2_fields(self):
        order_rows = [
            {
                "order_id": "ord-1",
                "session_id": "sess-1",
                "restaurant_id": "primo-too-amherst",
                "restaurant_display_name": "Primo Too - Amherst",
                "original_restaurant_text": "Primo Too",
                "provider": "ubereats",
                "provider_reference": "UE-9001",
                "order_date": date(2026, 11, 18),
                "order_at": datetime(2026, 11, 18, 18, 10, tzinfo=timezone.utc),
                "date_precision": "timestamp",
                "order_date_text": "Nov 18, 2026 1:10 PM",
                "currency": "USD",
                "total_cents": 3200,
                "input_version": "ver-1",
                "updated_at": datetime(2026, 11, 18, 18, 15, tzinfo=timezone.utc),
            }
        ]
        item_rows = [
            {
                "line_id": "line-1",
                "order_id": "ord-1",
                "line_number": 1,
                "original_name": "Burger",
                "normalized_name": "burger",
                "quantity": 2,
                "receipt_amount_cents": 2400,
                "amount_basis": "line",
                "confirmed_unit_cents": None,
                "confirmed_line_cents": 2400,
            }
        ]
        client = Mock()
        client.query.return_value.result.side_effect = [order_rows, item_rows]
        orders = repository.read_orders("sess-1", backend_version="v2", dataset="crumbs_v2_dev", client=client)

        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["restaurant"], "Primo Too - Amherst")
        self.assertEqual(orders[0]["order_reference"], "UE-9001")
        self.assertEqual(orders[0]["date_precision"], "timestamp")
        self.assertEqual(orders[0]["items"][0]["name"], "Burger")
        self.assertEqual(orders[0]["items"][0]["price_cents"], 2400)
        self.assertEqual(orders[0]["items"][0]["amount_basis"], "line")

    def test_summarize_v2_queries_fact_orders_without_item_join_duplication(self):
        client = Mock()
        client.query.return_value.result.return_value = [{"restaurant": "Primo Too", "total_spent": 32.0}]
        rows = analytics.summarize("sess-1", backend_version="v2", dataset="crumbs_v2_dev", client=client)
        self.assertEqual(rows[0]["total_spent"], 32.0)
        sql = client.query.call_args.args[0]
        self.assertIn("`hackumass26.crumbs_v2_dev.fact_orders`", sql)
        self.assertNotIn("fact_order_items", sql)

    def test_ui_saved_order_correction_preserves_order_id_and_surfaces_collision(self):
        app = AppTest.from_file(str(ROOT / "frontend/app.py"))
        app.session_state["active_tab"] = "Receipt insights"
        app.session_state["session_id"] = "sess-1"
        app.session_state["saved_orders"] = [
            {
                "order_id": "ord-keep-id",
                "restaurant": "Primo Too",
                "original_restaurant_text": "Primo Too",
                "restaurant_id": "primo-too-amherst",
                "provider": "ubereats",
                "provider_reference": "UE-10",
                "order_date": date(2026, 11, 18),
                "date_precision": "date",
                "currency": "USD",
                "total_cents": 3200,
                "items": [
                    {
                        "name": "Burger",
                        "original_name": "Burger",
                        "quantity": 2,
                        "receipt_amount_cents": 2400,
                        "price_cents": 2400,
                        "amount_basis": "unknown",
                    }
                ],
            }
        ]
        updated_read = [dict(app.session_state["saved_orders"][0], total_cents=3000)]

        with patch.object(settings, "BACKEND_VERSION", "v2"), patch(
            "frontend.receipts.update_order"
        ) as mocked_update, patch("frontend.receipts.read_orders", return_value=updated_read), patch(
            "frontend.landing.get_catalog", return_value={}
        ), patch("frontend.receipt_savings.load_catalog", return_value={}):
            app.run(timeout=30)
            self.assertFalse(app.exception)
            basis_box = next(s for s in app.selectbox if s.label == "Amount basis")
            basis_box.set_value("line")
            next(b for b in app.button if b.label == "Save order correction").click().run()
            self.assertFalse(app.exception)
            mocked_update.assert_called_once()
            self.assertEqual(mocked_update.call_args.args[1], "ord-keep-id")
            self.assertEqual(mocked_update.call_args.args[2].items[0].amount_basis, "line")
            self.assertEqual(mocked_update.call_args.args[2].items[0].confirmed_line_cents, 2400)
            self.assertTrue(any("updated in place" in msg.value for msg in app.success))

            mocked_update.side_effect = ProviderReferenceCollisionError("Duplicate ref collision!")
            next(b for b in app.button if b.label == "Save order correction").click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any("Duplicate ref collision!" in msg.value for msg in app.error))


if __name__ == "__main__":
    unittest.main()
