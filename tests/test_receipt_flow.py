import unittest
import hashlib
from datetime import date
from io import BytesIO
from unittest.mock import patch

from streamlit.testing.v1 import AppTest
from shared.paths import ROOT
from receipt_extraction.schemas import Extraction, Order
from frontend.receipts import review_drafts


class ReceiptFlowTests(unittest.TestCase):
    def test_missing_years_preserve_explicit_and_invalid_dates(self):
        upload = BytesIO(b"a")
        upload.name = "a.png"
        original = Extraction(orders=[Order(order_date_text="Sep 19"),
            Order(order_date=date(2024, 9, 19)), Order(order_date_text="Feb 29"),
            Order(order_date_text="Yesterday")])
        result = review_drafts({"a": upload}, {"a": ("id", "uri", original)}, 2026)[0][3]
        self.assertEqual([o.order_date for o in result.orders],
            [date(2026, 9, 19), date(2024, 9, 19), None, None])
        self.assertIsNone(original.orders[0].order_date)
        self.assertTrue(result.warnings)

    def test_combined_review_and_batch_save(self):
        app = self.app()
        uploads = []
        drafts = {}
        for name in ("a.png", "b.png"):
            upload = BytesIO(name.encode())
            upload.name = name
            uploads.append(upload)
            drafts[hashlib.sha256(upload.getvalue()).hexdigest()] = (
                name, "s3://test/" + name, Extraction(orders=[Order(
                    restaurant=name, order_date_text="Sep 19", total_cents=1500)]))
        app.session_state["receipt_uploads"] = uploads
        app.session_state["receipt_drafts"] = drafts
        with patch("frontend.receipts.save") as save, patch("frontend.receipts.read_orders", return_value=[]):
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual(len(app.dataframe), 1)
            self.assertEqual(len(app.dataframe[0].value), 2)
            self.assertEqual(len(app.checkbox), 1)
            self.assertFalse(app.number_input)
            self.assertFalse(app.radio)
            app.checkbox[0].check().run()
            next(b for b in app.button if b.label == "Save confirmed orders").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(save.call_count, 2)
            from datetime import datetime
            from zoneinfo import ZoneInfo
            year = datetime.now(ZoneInfo("America/New_York")).year
            for call in save.call_args_list:
                self.assertEqual(call.args[3].orders[0].order_date, date(year, 9, 19))

    def app(self):
        app = AppTest.from_file(str(ROOT / "frontend/app.py"))
        app.session_state["active_tab"] = "Receipt insights"
        return app

    def test_extraction_does_not_require_ordering_habit(self):
        app = self.app()
        upload = BytesIO(b"receipt image")
        upload.name = "receipt.png"
        app.session_state["receipt_uploads"] = [upload]
        with patch("frontend.receipts.prepare", side_effect=RuntimeError("unavailable")) as extract:
            app.run()
            self.assertFalse(app.exception)
            self.assertFalse(app.radio)
            button = next(b for b in app.button if b.label == "Extract orders")
            self.assertFalse(button.disabled)
            button.click().run()
            extract.assert_called_once()
            self.assertFalse(app.exception)

    def test_facts_precede_habit_and_savings_remain_available(self):
        app = self.app()
        app.session_state["saved_orders"] = [{
            "order_id": "x", "restaurant": "Cafe", "currency": "USD",
            "total_cents": 1500, "order_date": date(2026, 11, 10), "items": [],
        }]
        with patch("frontend.receipt_savings.load_catalog", return_value={}):
            app.run()
            self.assertFalse(app.exception)
            self.assertTrue(any(m.label == "Known USD spending" for m in app.metric))
            habit = next(r for r in app.radio if "normal ordering habits" in r.label)
            self.assertIsNone(habit.value)
            self.assertFalse(any(b.label == "Keep the same" for b in app.button))
            habit.set_value("Usually more").run()
            self.assertFalse(app.exception)
            self.assertTrue(any(n.label == "Usual orders per week" for n in app.number_input))
            self.assertTrue(any(b.label == "Keep the same" for b in app.button))
            self.assertTrue(any(b.label == "Make a small change" for b in app.button))
            app.session_state["active_tab"] = "Home"
            with patch("frontend.landing.get_catalog", return_value={}):
                app.run()
            app.session_state["active_tab"] = "Receipt insights"
            app.run()
            self.assertEqual(next(r for r in app.radio if "normal ordering habits" in r.label).value, "Usually more")
            self.assertFalse(app.exception)
