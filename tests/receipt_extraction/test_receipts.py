import unittest
from io import BytesIO
from unittest.mock import patch, MagicMock
import httpx
from PIL import Image
from pydantic import ValidationError
from receipt_extraction.schemas import Extraction, Order
from receipt_extraction.images import normalize_image
from receipt_extraction.deduplication import order_id, remove_exact_duplicate_orders
from receipt_extraction import pipeline, repository, gemini_client
from frontend.receipt_savings import optimal_savings

class ReceiptTests(unittest.TestCase):
    @patch.object(pipeline, "extract_image")
    @patch.object(pipeline, "upload_image")
    @patch.object(pipeline, "normalize_image", return_value=b"png")
    def test_storage_failure_does_not_call_gemini(self, normalize, upload, extract):
        upload.side_effect = RuntimeError("private credential details")
        with self.assertRaises(pipeline.ReceiptPreparationError) as caught:
            pipeline.prepare(b"input", "session")
        message = gemini_client.extraction_error_message(caught.exception)
        self.assertIn("S3", message)
        self.assertIn("Gemini was not called", message)
        self.assertNotIn("private credential", message)
        extract.assert_not_called()

    @patch.object(pipeline, "upload_image")
    def test_invalid_image_identifies_stage(self, upload):
        with self.assertRaises(pipeline.ReceiptPreparationError) as caught:
            pipeline.prepare(b"not an image", "session")
        self.assertIn("image could not be processed", gemini_client.extraction_error_message(caught.exception))
        upload.assert_not_called()

    @patch.object(pipeline, "extract_image")
    @patch.object(pipeline, "upload_image", return_value="s3://bucket/key")
    @patch.object(pipeline, "normalize_image", return_value=b"png")
    def test_wrapped_gemini_error_keeps_quota_message(self, normalize, upload, extract):
        error = RuntimeError("private payload")
        error.code = 429
        extract.side_effect = error
        with self.assertRaises(pipeline.ReceiptPreparationError) as caught:
            pipeline.prepare(b"input", "session")
        self.assertIn("quota", gemini_client.extraction_error_message(caught.exception))

    def test_invalid_model_output_is_not_image_quality_error(self):
        try:
            Extraction.model_validate_json('{"orders":[{"total_cents":-1}]}')
        except ValidationError as exc:
            message = gemini_client.extraction_error_message(exc)
        self.assertIn("failed validation", message)
        self.assertNotIn("clearer screenshot", message)

    @patch.dict("os.environ", {"GEMINI_API_KEY": "test-placeholder"})
    @patch.object(gemini_client.genai, "Client")
    def test_gemini_response_validated(self, client):
        client.return_value.__enter__.return_value.models.generate_content.return_value.text = '{"orders":[{"restaurant":"Test","total_cents":1234}],"warnings":[]}'
        result = gemini_client.extract_image(b"png")
        self.assertEqual(result.orders[0].total_cents, 1234)
        config = client.return_value.__enter__.return_value.models.generate_content.call_args.kwargs["config"]
        self.assertIsNone(config.response_json_schema)
        self.assertIsNotNone(config.response_schema)
        self.assertNotIn("additionalProperties", str(gemini_client.api_schema()))
        self.assertEqual(Extraction.model_json_schema()["additionalProperties"], False)
    def test_oversize_rejected(self):
        with self.assertRaises(ValueError):
            normalize_image(b"x" * (10 * 1024 * 1024 + 1))
    def test_depleted_credit_message(self):
        error = Exception()
        error.code = 402
        error.message = "Your prepayment credits are depleted."
        message = gemini_client.extraction_error_message(error)
        self.assertIn("prepayment credits are depleted", message)
        self.assertIn("billing", message)

    def test_missing_credentials_message(self):
        message = gemini_client.extraction_error_message(
            ValueError("Gemini credentials are not configured for this deployment.")
        )
        self.assertIn("Gemini service is not configured", message)

    def test_empty_extraction_message(self):
        message = gemini_client.extraction_error_message(
            ValueError("Gemini returned no extraction. Try a clearer screenshot.")
        )
        self.assertIn("clear, uncropped receipt screenshot", message)

    def test_unavailable_model_message(self):
        error = Exception()
        error.code = 404
        message = gemini_client.extraction_error_message(error)
        self.assertIn("model is unavailable", message)
        self.assertIn("GEMINI_MODEL", message)

    def test_spend_cap_message(self):
        error = Exception()
        error.code = 403
        error.message = "Spend cap breached for project: projects/test"
        message = gemini_client.extraction_error_message(error)
        self.assertIn("spending cap", message)
        self.assertNotIn("denied access", message)

    def test_disabled_api_message(self):
        error = Exception()
        error.code = 403
        error.message = "Gemini API has not been used or it is disabled. secret-placeholder"
        message = gemini_client.extraction_error_message(error)
        self.assertIn("Enable", message)
        self.assertNotIn("secret-placeholder", message)

    def test_negative_money_rejected(self):
        with self.assertRaises(ValidationError):
            Order(total_cents=-1)
    def test_missing_stays_null(self):
        self.assertIsNone(Order().total_cents)
    def test_invalid_date_rejected(self):
        with self.assertRaises(ValidationError):
            Order(order_date="2026-02-30")
    def test_nonimage_rejected(self):
        with self.assertRaises(Exception):
            normalize_image(b"not an image")
    def test_convert_jpeg(self):
        data=BytesIO()
        Image.new("RGB",(20,20)).save(data,format="JPEG")
        self.assertTrue(normalize_image(data.getvalue()).startswith(b"\x89PNG"))
    def test_duplicate_reference_across_uploads(self):
        order=Order(provider="doordash",order_reference="123")
        self.assertEqual(order_id("s","a",0,order),order_id("s","b",2,order))
        self.assertNotEqual(order_id("s","a",0,order),order_id("t","a",0,order))
    def test_no_reference_keeps_distinct_orders(self):
        self.assertNotEqual(order_id("s","a",0,Order()),order_id("s","a",1,Order()))
    def test_exact_duplicate_orders_are_removed(self):
        order=Order(restaurant="Cafe",total_cents=1200,order_date="2026-11-15")
        changed=order.model_dump()
        changed["total_cents"]=1300
        extraction,removed=remove_exact_duplicate_orders(Extraction(orders=[order,order,Order(**changed)]))
        self.assertEqual(removed,1)
        self.assertEqual(len(extraction.orders),2)
        self.assertIn("exact duplicate", extraction.warnings[0])
    def test_optimal_savings_uses_historical_actual_paid_baseline(self):
        sources=[dict(id=provider,provider=provider,restaurant_id="cafe-amherst",
                      expected_heading="Cafe",fulfillment_mode="DELIVERY")
                 for provider in ("ubereats","doordash")]
        historical={
            "ord-1": {
                "order_id": "ord-1",
                "eligible": True,
                "order_date": "2026-11-18",
                "freshness_summary": "same-day observation",
                "providers": {
                    "ubereats": {
                        "snapshot_id": "snap-ue",
                        "observed_date_ny": "2026-11-18",
                        "day_gap": 0,
                        "abs_day_gap": 0,
                        "is_future": False,
                        "freshness_label": "same-day observation",
                        "items": [{"observed_name": "Pizza", "normalized_name": "pizza", "price_cents": 1200, "currency": "USD", "price_kind": "displayed"}],
                    },
                    "doordash": {
                        "snapshot_id": "snap-dd",
                        "observed_date_ny": "2026-11-18",
                        "day_gap": 0,
                        "abs_day_gap": 0,
                        "is_future": False,
                        "freshness_label": "same-day observation",
                        "items": [{"observed_name": "Pizza", "normalized_name": "pizza", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"}],
                    },
                },
            }
        }
        orders=[{
            "order_id": "ord-1",
            "restaurant_id": "cafe-amherst",
            "restaurant": "Cafe",
            "provider": "Uber Eats",
            "order_date": "2026-11-18",
            "currency": "USD",
            "items": [{"name": "Pizza", "quantity": 2, "receipt_amount_cents": 2400, "amount_basis": "line"}],
        }]
        result=optimal_savings(orders, sources, historical_menus=historical)
        self.assertEqual(result["savings_cents"], 400)
        self.assertEqual(result["comparable_lines"], 1)
    @patch.object(pipeline,"extract_image")
    @patch.object(pipeline,"upload_image",return_value="s3://bucket/key")
    @patch.object(pipeline,"normalize_image",return_value=b"png")
    def test_prepare_does_not_save(self,normalize,upload,extract):
        extract.return_value=Extraction(orders=[Order(restaurant="Test")])
        identifier,uri,result=pipeline.prepare(b"input","session")
        upload.assert_called_once_with(b"png","session",identifier)
        extract.assert_called_once_with(b"png")
        self.assertEqual(uri,"s3://bucket/key")
    @patch.object(repository,"get_client")
    def test_save_parameterized(self,client):
        repository.save("session","upload","s3://bucket/key",Extraction(orders=[Order(restaurant="O'Reilly")]))
        args,kwargs=client.return_value.query.call_args
        self.assertNotIn("O'Reilly",args[0])
        self.assertIn("BEGIN TRANSACTION",args[0])
        client.return_value.query.return_value.result.assert_called_once()
    @patch.object(repository,"get_client")
    def test_duplicate_reference_rejected_before_write(self,client):
        order=Order(provider="test",order_reference="123")
        with self.assertRaises(ValueError):
            repository.save("s","u","uri",Extraction(orders=[order,order]))
        client.assert_not_called()

    @patch.object(gemini_client.time, "sleep")
    @patch.dict("os.environ", {"GEMINI_API_KEY": "test-placeholder"})
    @patch.object(gemini_client.genai, "Client")
    def test_extract_image_retries_transient_read_error(self, client, mock_sleep):
        good_response = MagicMock(text='{"orders":[{"restaurant":"Test","total_cents":500}],"warnings":[]}')
        client.return_value.__enter__.return_value.models.generate_content.side_effect = [
            httpx.ReadError("connection reset"),
            good_response,
        ]
        result = gemini_client.extract_image(b"png")
        self.assertEqual(result.orders[0].total_cents, 500)
        self.assertEqual(client.return_value.__enter__.return_value.models.generate_content.call_count, 2)
        mock_sleep.assert_called_once_with(1)

    def test_transient_read_error_message(self):
        message = gemini_client.extraction_error_message(httpx.ReadError("connection reset"))
        self.assertIn("temporary network error", message)
        self.assertIn("retry", message.lower())

if __name__ == "__main__":
    unittest.main()
