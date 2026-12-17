"""Stage 2 tests: deterministic IDs, validation gates, candidate staging, and S3 replay without paid fetches."""
import argparse
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from google.api_core import exceptions as api_exceptions

from menu_ingestion import ingest_menu as pipeline
from menu_ingestion import publication, validation
from tests.menu_ingestion.test_menu_parser import ITEM, STORE, card, page


def _fake_cfg():
    return {
        "id": "primo-too",
        "restaurant_id": "primo-too-amherst",
        "provider": "ubereats",
        "store_id": STORE,
        "expected_heading": "Primo too Amherst",
        "url": "https://www.ubereats.com/store/primo-too-amherst/x?diningMode=DELIVERY",
        "currency": "USD",
        "fulfillment_mode": "DELIVERY",
        "bucket": "student-delivery-raw-lightriver3010",
        "project": "hackumass26",
        "region": "us-east-1",
        "location": "US",
        "profile": None,
        "html_only_tested": False,
        "html_only_matches_js": False,
    }


def _fake_s3(html_bytes, manifest_bytes):
    s3 = MagicMock()
    s3.exceptions.ClientError = Exception
    stored = {
        f"raw/menus/ubereats/primo-too/{json.loads(manifest_bytes)['run_id']}/response.html": html_bytes,
        f"raw/menus/ubereats/primo-too/{json.loads(manifest_bytes)['run_id']}/manifest.json": manifest_bytes,
    }

    def download_fileobj(bucket, key, bio):
        if key not in stored:
            raise KeyError(key)
        bio.write(stored[key])

    def put_object(**kwargs):
        stored[kwargs["Key"]] = kwargs["Body"]

    s3.download_fileobj.side_effect = download_fileobj
    s3.put_object.side_effect = put_object
    s3._stored = stored
    return s3


def _fake_bq(existing_status=None, expired=False):
    client = MagicMock()
    client.get_table.return_value = SimpleNamespace(schema=[])
    queries = []

    def query(sql, **kwargs):
        queries.append((sql, kwargs))
        job = MagicMock()
        if "snapshot_expiry_ledger" in sql:
            job.result.return_value = [{"snapshot_id": "x", "reason": "pruned"}] if expired else []
        elif "SELECT status FROM" in sql:
            job.result.return_value = [{"status": existing_status}] if existing_status else []
        elif "COUNT(*) AS n" in sql:
            rows_cnt = len(client._last_loaded_rows)
            job.result.return_value = [SimpleNamespace(n=rows_cnt, unique_n=rows_cnt)]
        else:
            job.result.return_value = []
        return job

    def load_table_from_json(rows, stage_id, **kwargs):
        client._last_loaded_rows = list(rows)
        job = MagicMock()
        job.result.return_value = None
        return job

    client._last_loaded_rows = []
    client.query.side_effect = query
    client.load_table_from_json.side_effect = load_table_from_json
    client._queries = queries
    return client


class Stage2ValidationTests(unittest.TestCase):
    def test_deterministic_ids_and_name_normalization(self):
        item_a = validation.deterministic_menu_item_id("primo-too", "ubereats", "item-1")
        item_b = validation.deterministic_menu_item_id("primo-too", "ubereats", "item-1")
        item_other = validation.deterministic_menu_item_id("primo-too-doordash", "doordash", "item-1")
        self.assertEqual(item_a, item_b)
        self.assertNotEqual(item_a, item_other)

        snap_1 = validation.deterministic_snapshot_id("run-1", "ubereats-dual-v5", "v2")
        snap_2 = validation.deterministic_snapshot_id("run-1", "ubereats-dual-v5", "v2")
        snap_v6 = validation.deterministic_snapshot_id("run-1", "ubereats-dual-v6", "v2")
        self.assertEqual(snap_1, snap_2)
        self.assertNotEqual(snap_1, snap_v6)

        self.assertEqual(validation.normalize_item_name("  Café\u00a0 12 oz. (Hot) "), "café 12 oz. (hot)")

    def test_customization_skips_pass_while_unpriced_listings_fail(self):
        cfg = _fake_cfg()
        manifest = {
            "run_id": "11111111-1111-4111-8111-111111111111",
            "store_id": STORE,
            "source_id": cfg["id"],
            "restaurant_id": cfg["restaurant_id"],
            "provider": "ubereats",
            "currency": "USD",
            "fulfillment_mode": "DELIVERY",
        }
        items = [{"source_item_id": ITEM, "item_name": "Roast Beef", "price_cents": 1599, "price_kind": "displayed"}]

        ok_report = validation.validate_candidate_snapshot(
            manifest,
            cfg,
            items,
            [{"item_id": "opt-1", "reason": "Customization option skipped", "severity": "excluded_option"}],
            card_count=2,
        )
        self.assertTrue(ok_report["passed"])
        self.assertEqual(ok_report["excluded_option_count"], 1)
        self.assertEqual(ok_report["failed_listing_count"], 0)

        bad_report = validation.validate_candidate_snapshot(
            manifest,
            cfg,
            items,
            [{"item_id": "bad-1", "reason": "Missing displayed price", "severity": "error"}],
            card_count=2,
        )
        self.assertFalse(bad_report["passed"])
        self.assertEqual(bad_report["failed_listing_count"], 1)

        mismatch_report = validation.validate_candidate_snapshot(
            manifest,
            cfg,
            items,
            [],
            card_count=1,
            staged_count=2,
            final_count=1,
        )
        self.assertFalse(mismatch_report["passed"])


class Stage2ReplayAndPublicationTests(unittest.TestCase):
    def test_replay_stages_identical_candidate_with_original_observed_at_and_no_paid_fetch(self):
        cfg = _fake_cfg()
        run_id = "22222222-2222-4222-8222-222222222222"
        html_bytes = page(card("$15.99")).encode("utf-8")
        observed_at = "2026-11-18T17:00:00+00:00"
        manifest = {
            "run_id": run_id,
            "requested_at": "2026-11-18T16:59:50+00:00",
            "observed_at": observed_at,
            "source_url": cfg["url"],
            "store_id": STORE,
            "source_id": cfg["id"],
            "restaurant_id": cfg["restaurant_id"],
            "provider": "ubereats",
            "expected_heading": "Primo too Amherst",
            "currency": "USD",
            "fulfillment_mode": "DELIVERY",
            "raw_uri": f"s3://{cfg['bucket']}/raw/menus/ubereats/primo-too/{run_id}/response.html",
            "sha256": hashlib.sha256(html_bytes).hexdigest(),
            "coverage": "Rendered cards only",
            "fetch_options": {"js_render": True, "premium_proxy": False},
        }
        s3 = _fake_s3(html_bytes, json.dumps(manifest).encode("utf-8"))
        bq = _fake_bq()
        aws_sess = MagicMock()
        aws_sess.client.return_value = s3
        args = argparse.Namespace(
            fetch_only=False,
            replay=run_id,
            resume_local=None,
            batch_id=None,
            backend="v2",
            dataset="crumbs_v2_dev",
            stage_only=True,
            replace_equal=False,
            allow_nondev_dataset=False,
        )
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(pipeline, "ARTIFACTS_ROOT", Path(tmpdir)), \
             patch.object(pipeline, "session", return_value=aws_sess), \
             patch.object(pipeline.bigquery, "Client", return_value=bq), \
             patch.object(pipeline.requests, "get", side_effect=AssertionError("Replay must not call ZenRows")):
            code = pipeline.run_source(cfg, args, run_id)

        self.assertEqual(code, 0)
        sql_texts = [q[0] for q in bq._queries]
        self.assertTrue(any("hackumass26.crumbs_v2_dev.menu_price_candidates" in s for s in sql_texts))
        self.assertFalse(any("hackumass26.raw." in s for s in sql_texts))
        self.assertFalse(any("BEGIN TRANSACTION;" in s and "current_menus" in s for s in sql_texts))

        cand_rows = publication.build_candidate_rows(
            validation.deterministic_snapshot_id(run_id, pipeline.VERSIONS["ubereats"], pipeline.TRANSFORM_VERSION),
            manifest,
            cfg,
            [{"source_item_id": ITEM, "item_name": "Roast Beef", "price_cents": 1599, "price_kind": "displayed", "category": "Grinders"}],
        )
        self.assertEqual(cand_rows[0]["observed_at"], observed_at)
        self.assertEqual(cand_rows[0]["normalized_name"], "roast beef")
        self.assertEqual(cand_rows[0]["category"], "Grinders")

    def test_unpriced_listing_blocks_approval_and_leaves_current_menus_untouched(self):
        cfg = _fake_cfg()
        run_id = "33333333-3333-4333-8333-333333333333"
        bad_card = card("Priced by add-ons").replace(ITEM, "11111111-1111-4111-8111-111111111111")
        html_bytes = page(card("$15.99") + bad_card).encode("utf-8")
        manifest = {
            "run_id": run_id,
            "requested_at": "2026-11-18T16:59:50+00:00",
            "observed_at": "2026-11-18T17:00:00+00:00",
            "source_url": cfg["url"],
            "store_id": STORE,
            "source_id": cfg["id"],
            "restaurant_id": cfg["restaurant_id"],
            "provider": "ubereats",
            "expected_heading": "Primo too Amherst",
            "currency": "USD",
            "fulfillment_mode": "DELIVERY",
            "raw_uri": f"s3://{cfg['bucket']}/raw/menus/ubereats/primo-too/{run_id}/response.html",
            "sha256": hashlib.sha256(html_bytes).hexdigest(),
            "coverage": "Rendered cards only",
            "fetch_options": {"js_render": True, "premium_proxy": False},
        }
        s3 = _fake_s3(html_bytes, json.dumps(manifest).encode("utf-8"))
        bq = _fake_bq()
        aws_sess = MagicMock()
        aws_sess.client.return_value = s3
        args = argparse.Namespace(
            fetch_only=False,
            replay=run_id,
            resume_local=None,
            batch_id=None,
            backend="v2",
            dataset="crumbs_v2_dev",
            stage_only=False,
            replace_equal=False,
            allow_nondev_dataset=False,
        )
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(pipeline, "ARTIFACTS_ROOT", Path(tmpdir)), \
             patch.object(pipeline, "session", return_value=aws_sess), \
             patch.object(pipeline.bigquery, "Client", return_value=bq):
            code = pipeline.run_source(cfg, args, run_id)

        self.assertEqual(code, 1)
        sql_texts = [q[0] for q in bq._queries]
        self.assertFalse(any("INSERT INTO" in s and "current_menus" in s for s in sql_texts))
        self.assertFalse(any("UPDATE" in s and "current_menus" in s for s in sql_texts))
        self.assertTrue(any("SET status = 'failed'" in s and "status != 'approved'" in s for s in sql_texts))
        self.assertTrue(any("ingestion_attempts" in s for s in sql_texts))

    def test_already_approved_snapshot_not_overwritten_on_retry_and_tx_retries_abort(self):
        bq = _fake_bq(existing_status="approved")
        header = {"snapshot_id": "snap-1", "raw_run_id": "run-1"}
        result = publication.stage_candidate_snapshot(bq, "hackumass26", "crumbs_v2_dev", "US", header, [])
        self.assertEqual(result["status"], "already_approved")
        bq.load_table_from_json.assert_not_called()

        tx_client = MagicMock()
        aborted_job = MagicMock()
        aborted_job.result.side_effect = [api_exceptions.Aborted("conflict"), None]
        tx_client.query.return_value = aborted_job
        with patch.object(publication.time, "sleep"):
            publication.approve_and_publish_snapshot(tx_client, "hackumass26", "crumbs_v2_dev", "US", "snap-1")
        self.assertEqual(aborted_job.result.call_count, 2)
        tx_sql = tx_client.query.call_args.args[0]
        self.assertIn("target_observed > current_observed", tx_sql)
        self.assertIn("SET status = 'superseded'", tx_sql)


if __name__ == "__main__":
    unittest.main()
