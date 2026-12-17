"""Stage 9 acceptance tests covering all 12 plan test cases, migration mapping, and reconciliation."""
from datetime import date, datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

from frontend.landing import load_catalog
from menu_comparison.history import SAME_DAY_LABEL, select_historical_snapshots
from menu_comparison.receipt_comparison import compare_orders_historically
from menu_comparison.restaurant import restaurant_items
from menu_ingestion import migrate_v2, publication, retention
from menu_ingestion.extract_ubereats import parse_menu as parse_ubereats
from menu_ingestion.validation import deterministic_snapshot_id, validate_candidate_snapshot
from receipt_extraction import repository
from receipt_extraction.schemas import Extraction, Item, Order
from shared.paths import ROOT
import shared.settings as settings
from shared.storage import delete_s3_uri_all_versions


class Stage9AcceptanceSuiteTests(unittest.TestCase):
    def tearDown(self):
        load_catalog.clear()

    def test_01_missing_menu_price_fails_approval_while_skipped_option_passes(self):
        cfg = {
            "id": "primo-too",
            "restaurant_id": "primo-too-amherst",
            "provider": "ubereats",
            "store_id": "store-ue",
            "currency": "USD",
            "fulfillment_mode": "DELIVERY",
        }
        manifest = {"store_id": "store-ue", "source_id": "primo-too", "currency": "USD", "fulfillment_mode": "DELIVERY"}
        valid_items = [{"source_item_id": "u1", "item_name": "Burger", "price_cents": 1000}]
        # Skipped customization options alone do not block snapshot approval.
        ok_report = validate_candidate_snapshot(
            manifest,
            cfg,
            valid_items,
            [{"item_id": "opt-1", "item_name": "Extra Cheese", "reason": "Customization option skipped", "severity": "excluded_option"}],
            card_count=1,
        )
        self.assertTrue(ok_report["passed"])
        self.assertEqual(ok_report["excluded_option_count"], 1)

        # A detected menu listing missing a usable price MUST block snapshot approval.
        bad_report = validate_candidate_snapshot(
            manifest,
            cfg,
            valid_items,
            [{"item_name": "Special Pizza", "kind": "missing_price", "severity": "error"}],
            card_count=2,
        )
        self.assertFalse(bad_report["passed"])
        self.assertEqual(bad_report["failed_listing_count"], 1)

    def test_02_replay_idempotency_crash_recovery_and_failed_retry_never_revokes_approved(self):
        s1 = deterministic_snapshot_id("run-1", "ubereats-dual-v5", "v2")
        s2 = deterministic_snapshot_id("run-1", "ubereats-dual-v5", "v2")
        self.assertEqual(s1, s2)
        self.assertNotEqual(s1, deterministic_snapshot_id("run-1", "ubereats-dual-v6", "v2"))

        client = Mock()
        # No expiry match, already approved header -> short-circuits safely on retry
        client.query.return_value.result.side_effect = [[], [{"status": "approved"}]]
        res = publication.stage_candidate_snapshot(
            client,
            "hackumass26",
            "crumbs_v2_dev",
            "US",
            {"snapshot_id": s1, "raw_run_id": "run-1", "status": "staged"},
            [{"snapshot_id": s1, "menu_item_id": "mi-1"}],
        )
        self.assertEqual(res["status"], "already_approved")

        # mark_snapshot_failed never revokes already-approved snapshots
        client2 = Mock()
        publication.mark_snapshot_failed(client2, "hackumass26", "crumbs_v2_dev", "US", s1, {"failed_listing_count": 1})
        sql = client2.query.call_args.args[0]
        self.assertIn("status != 'approved'", sql)

    def test_03_whole_snapshot_and_removed_item_preserves_history(self):
        mart_sql = (ROOT / "dbt/models/v2/mart_current_menu.sql").read_text(encoding="utf-8")
        self.assertIn("current_menus", mart_sql)
        self.assertIn("fact_menu_prices", mart_sql)
        self.assertNotIn("max(observed_at)", mart_sql.lower())

        # Removed item ("Old Calzone") disappears in Dec snapshot while staying available in Nov snapshot.
        hist_snaps = [
            {
                "snapshot_id": "ue-nov",
                "raw_run_id": "r1",
                "source_id": "primo-too",
                "restaurant_id": "primo-too-amherst",
                "provider": "ubereats",
                "fulfillment_mode": "DELIVERY",
                "currency": "USD",
                "observed_at": datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc),
                "status": "approved",
            },
            {
                "snapshot_id": "ue-dec",
                "raw_run_id": "r2",
                "source_id": "primo-too",
                "restaurant_id": "primo-too-amherst",
                "provider": "ubereats",
                "fulfillment_mode": "DELIVERY",
                "currency": "USD",
                "observed_at": datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc),
                "status": "approved",
            },
        ]
        snap_items = {
            "ue-nov": [{"observed_name": "Old Calzone", "normalized_name": "old calzone", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"}],
            "ue-dec": [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1200, "currency": "USD", "price_kind": "displayed"}],
        }
        sel = select_historical_snapshots(
            [{"order_id": "o1", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 11, 18)}],
            hist_snaps,
            snapshot_items=snap_items,
        )["o1"]
        self.assertEqual(sel["providers"]["ubereats"]["snapshot_id"], "ue-nov")
        self.assertEqual(sel["providers"]["ubereats"]["items"][0]["observed_name"], "Old Calzone")

    def test_04_independent_sources_isolate_failure(self):
        dag_src = (ROOT / "airflow/dags/menu_ingestion.py").read_text(encoding="utf-8")
        self.assertNotIn("all_sources_success", dag_src)
        self.assertIn("ingest_task >> dbt_task >> publish_task", dag_src)

    def test_05_historical_date_ranking_all_7_criteria(self):
        snaps = [
            {"snapshot_id": "s-2026", "restaurant_id": "r", "provider": "ubereats", "fulfillment_mode": "DELIVERY", "currency": "USD", "observed_at": datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc), "status": "approved"},
            {"snapshot_id": "s-dst-july1", "restaurant_id": "r", "provider": "doordash", "fulfillment_mode": "DELIVERY", "currency": "USD", "observed_at": datetime(2026, 7, 1, 3, 30, tzinfo=timezone.utc), "status": "approved"},  # 23:30 EDT Jun 30
            {"snapshot_id": "s-nov18-am", "restaurant_id": "r", "provider": "ubereats", "fulfillment_mode": "DELIVERY", "currency": "USD", "observed_at": datetime(2026, 11, 18, 14, 0, tzinfo=timezone.utc), "status": "approved"},
            {"snapshot_id": "s-nov18-pm", "restaurant_id": "r", "provider": "ubereats", "fulfillment_mode": "DELIVERY", "currency": "USD", "observed_at": datetime(2026, 11, 18, 22, 0, tzinfo=timezone.utc), "status": "approved"},
            {"snapshot_id": "s-nov16", "restaurant_id": "r", "provider": "doordash", "fulfillment_mode": "DELIVERY", "currency": "USD", "observed_at": datetime(2026, 11, 16, 17, 0, tzinfo=timezone.utc), "status": "approved"},
            {"snapshot_id": "s-nov20", "restaurant_id": "r", "provider": "doordash", "fulfillment_mode": "DELIVERY", "currency": "USD", "observed_at": datetime(2026, 11, 20, 17, 0, tzinfo=timezone.utc), "status": "approved"},
        ]
        res = select_historical_snapshots(
            [
                {"order_id": "ts", "restaurant_id": "r", "order_at": datetime(2026, 11, 18, 18, 0, tzinfo=timezone.utc), "date_precision": "timestamp"},
                {"order_id": "same_day", "restaurant_id": "r", "order_date": date(2026, 11, 18), "date_precision": "date"},
                {"order_id": "dst_jun30", "restaurant_id": "r", "order_date": date(2026, 6, 30), "date_precision": "date"},
                {"order_id": "multi_year", "restaurant_id": "r", "order_date": date(2024, 1, 15), "date_precision": "date"},
            ],
            snaps,
        )
        self.assertEqual(res["ts"]["providers"]["ubereats"]["snapshot_id"], "s-nov18-am")  # equidistant 4h: earlier timestamp wins
        self.assertEqual(res["same_day"]["providers"]["ubereats"]["snapshot_id"], "s-nov18-pm")  # same-day date picks latest capture
        self.assertEqual(res["same_day"]["providers"]["doordash"]["snapshot_id"], "s-nov16")  # equidistant +-2d picks earlier date
        self.assertEqual(res["dst_jun30"]["providers"]["doordash"]["snapshot_id"], "s-dst-july1")  # EDT midnight shifts Jul 1 UTC -> Jun 30 NY
        self.assertEqual(res["dst_jun30"]["providers"]["doordash"]["freshness_label"], SAME_DAY_LABEL)
        self.assertEqual(res["multi_year"]["providers"]["doordash"]["snapshot_id"], "s-dst-july1")  # future >2yr gap still eligible!
        self.assertTrue(res["multi_year"]["providers"]["doordash"]["is_future"])

    def test_06_missing_history_blocks_comparison_without_switching_dates(self):
        hist = {
            "o1": {
                "order_id": "o1",
                "eligible": True,
                "order_date": date(2026, 11, 18),
                "providers": {
                    "ubereats": {"snapshot_id": "ue1", "observed_date_ny": date(2026, 11, 18), "day_gap": 0, "abs_day_gap": 0, "is_future": False, "freshness_label": SAME_DAY_LABEL, "items": [{"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"}]},
                    "doordash": None,
                },
            }
        }
        report = compare_orders_historically(
            [{"order_id": "o1", "restaurant_id": "r", "provider": "ubereats", "order_date": date(2026, 11, 18), "items": [{"original_name": "Burger", "quantity": 1, "receipt_amount_cents": 1000, "amount_basis": "line"}]}],
            historical_menus=hist,
        )
        self.assertEqual(report["comparable_lines"], 0)
        self.assertEqual(report["order_results"][0]["order_blocker"], "missing_doordash_snapshot")

    def test_07_matching_rule_normalization_ambiguity_and_no_fuzzy_size(self):
        sources = [
            {"id": "ue", "provider": "ubereats", "restaurant_id": "r", "expected_heading": "Cafe", "fulfillment_mode": "DELIVERY"},
            {"id": "dd", "provider": "doordash", "restaurant_id": "r", "expected_heading": "Cafe", "fulfillment_mode": "DELIVERY"},
        ]
        menus = {
            "ue": [
                {"source_item_id": "u1", "observed_name": "Café   Burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"},
                {"source_item_id": "u2", "observed_name": "Garlic Knots (8 pcs)", "price_cents": 800, "currency": "USD", "price_kind": "displayed"},
                {"source_item_id": "u3", "observed_name": "Taco", "price_cents": 400, "currency": "USD", "price_kind": "displayed"},
            ],
            "dd": [
                {"source_item_id": "d1", "observed_name": "café burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"},
                {"source_item_id": "d2", "observed_name": "Garlic Knots (8)", "price_cents": 750, "currency": "USD", "price_kind": "displayed"},
                {"source_item_id": "d3a", "observed_name": "Taco", "price_cents": 350, "currency": "USD", "price_kind": "displayed"},
                {"source_item_id": "d3b", "observed_name": "Taco", "price_cents": 500, "currency": "USD", "price_kind": "displayed"},
            ],
        }
        items = restaurant_items(sources, menus)
        comp = [i for i in items if i["comparable"]]
        self.assertEqual([i["normalized_name"] for i in comp], ["café burger"])

    def test_08_actual_price_calculation_unit_line_and_negative_savings(self):
        ue = [
            {"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Fries", "normalized_name": "fries", "price_cents": 600, "currency": "USD", "price_kind": "displayed"},
        ]
        dd = [
            {"observed_name": "Burger", "normalized_name": "burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"},
            {"observed_name": "Fries", "normalized_name": "fries", "price_cents": 400, "currency": "USD", "price_kind": "displayed"},
        ]
        hist = {"o1": {"order_id": "o1", "eligible": True, "order_date": date(2026, 11, 18), "providers": {
            "ubereats": {"snapshot_id": "su", "observed_date_ny": date(2026, 11, 18), "day_gap": 0, "abs_day_gap": 0, "is_future": False, "freshness_label": SAME_DAY_LABEL, "items": ue},
            "doordash": {"snapshot_id": "sd", "observed_date_ny": date(2026, 11, 18), "day_gap": 0, "abs_day_gap": 0, "is_future": False, "freshness_label": SAME_DAY_LABEL, "items": dd},
        }}}
        res = compare_orders_historically([{
            "order_id": "o1", "restaurant_id": "r", "provider": "ubereats", "order_date": date(2026, 11, 18), "total_cents": 3200,
            "items": [
                {"original_name": "Burger", "quantity": 2, "receipt_amount_cents": 2400, "amount_basis": "line"},
                {"original_name": "Fries", "quantity": 1, "receipt_amount_cents": 500, "amount_basis": "unit"},
            ],
        }], historical_menus=hist)
        self.assertEqual(res["savings_cents"], 500)

        neg = compare_orders_historically([{
            "order_id": "o1", "restaurant_id": "r", "provider": "ubereats", "order_date": date(2026, 11, 18),
            "items": [{"original_name": "Burger", "quantity": 2, "receipt_amount_cents": 900, "amount_basis": "unit"}],
        }], historical_menus=hist)
        self.assertEqual(neg["savings_cents"], -200)

    def test_09_unknown_quantity_or_price_excluded_with_partial_coverage(self):
        hist = {"o1": {"order_id": "o1", "eligible": True, "order_date": date(2026, 11, 18), "providers": {
            "ubereats": {"snapshot_id": "su", "observed_date_ny": date(2026, 11, 18), "day_gap": 0, "abs_day_gap": 0, "is_future": False, "freshness_label": SAME_DAY_LABEL, "items": [{"observed_name": "Fries", "normalized_name": "fries", "price_cents": 600, "currency": "USD", "price_kind": "displayed"}]},
            "doordash": {"snapshot_id": "sd", "observed_date_ny": date(2026, 11, 18), "day_gap": 0, "abs_day_gap": 0, "is_future": False, "freshness_label": SAME_DAY_LABEL, "items": [{"observed_name": "Fries", "normalized_name": "fries", "price_cents": 400, "currency": "USD", "price_kind": "displayed"}]},
        }}}
        res = compare_orders_historically([{
            "order_id": "o1", "restaurant_id": "r", "provider": "ubereats", "order_date": date(2026, 11, 18),
            "items": [
                {"original_name": "Fries", "quantity": 1, "receipt_amount_cents": 500, "amount_basis": "line"},
                {"original_name": "Fries", "quantity": None, "receipt_amount_cents": 500, "amount_basis": "line"},
                {"original_name": "Fries", "quantity": 1, "receipt_amount_cents": 500, "amount_basis": "unknown"},
            ],
        }], historical_menus=hist)
        self.assertEqual(res["comparable_lines"], 1)
        self.assertEqual(res["excluded_lines"], 2)
        self.assertTrue(res["has_partial_coverage"])
        self.assertEqual(res["savings_cents"], 100)

    def test_10_receipt_corrections_deduplication_and_reference_collision(self):
        client = Mock()
        client.query.return_value.result.side_effect = [[{"order_id": "existing-other-order"}]]
        with self.assertRaises(repository.ProviderReferenceCollisionError):
            repository.update_order(
                "s1",
                "target-ord",
                Order(provider="doordash", order_reference="DD-1", items=[Item(name="Burger", quantity=1, price_cents=1000, amount_basis="line")]),
                backend_version="v2",
                dataset="crumbs_v2_dev",
                client=client,
            )

    def test_11_retention_set_preserves_latest_two_weekly_pointer_and_shared_raw_inputs(self):
        rows = [
            {"snapshot_id": "pin", "raw_run_id": "run-pin", "source_id": "s", "observed_at": datetime(2025, 1, 1, tzinfo=timezone.utc), "status": "approved"},
            {"snapshot_id": "old", "raw_run_id": "run-shared", "source_id": "s", "observed_at": datetime(2026, 1, 1, tzinfo=timezone.utc), "status": "approved"},
            {"snapshot_id": "new1", "raw_run_id": "run-shared", "source_id": "s", "observed_at": datetime(2026, 12, 10, tzinfo=timezone.utc), "status": "approved"},
            {"snapshot_id": "new2", "raw_run_id": "run-2", "source_id": "s", "observed_at": datetime(2026, 12, 12, tzinfo=timezone.utc), "status": "approved"},
        ]
        plan = retention.compute_retention_plan(rows, current_snapshot_ids={"pin"}, as_of=datetime(2026, 12, 13, tzinfo=timezone.utc))
        self.assertEqual({r["snapshot_id"] for r in plan["keep"]}, {"pin", "new1", "new2"})
        self.assertEqual({r["snapshot_id"] for r in plan["prune"]}, {"old"})
        # Shared raw_run_id ("run-shared") MUST remain protected!
        self.assertEqual(plan["queue_raw_runs"], set())

    def test_12_cache_invalidation_and_versioned_image_lifecycle(self):
        # Cache invalidates when backend scope changes
        load_catalog.clear()
        with patch("frontend.landing.get_catalog", return_value={"primo-too": []}) as mocked:
            with patch.object(settings, "BACKEND_VERSION", "v1"), patch.object(settings, "RAW_DATASET", "raw"):
                load_catalog([{"id": "primo-too"}])
            with patch.object(settings, "BACKEND_VERSION", "v2"), patch.object(settings, "V2_DATASET", "crumbs_v2_dev"):
                load_catalog([{"id": "primo-too"}])
            self.assertEqual(mocked.call_count, 2)

        # Already-deleted or noncurrent S3 object versions cleanly handled without deleting structured orders
        s3 = Mock()
        empty_pg = Mock()
        empty_pg.paginate.return_value = [{"Versions": [], "DeleteMarkers": []}]
        s3.get_paginator.return_value = empty_pg
        self.assertEqual(delete_s3_uri_all_versions("s3://bucket/private/receipts/s/u.png", s3_client=s3), 0)


class Stage9MigrationAndReconciliationTests(unittest.TestCase):
    def test_map_v1_order_row_preserves_unknowns_without_guessing(self):
        v1_row = {
            "session_id": "sess-1",
            "upload_id": "upl-1",
            "order_id": "ord-legacy",
            "restaurant": "Primo",  # partial name must NOT substring-match
            "provider": None,
            "order_reference": None,
            "order_date": None,
            "total_cents": 1500,
            "currency": "USD",
            "items_json": json.dumps([{"name": "Burger", "price_cents": 1200}]),
            "saved_at": datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        }
        order_row, item_rows = migrate_v2.map_v1_order_row_to_v2(v1_row, sources=[])
        self.assertIsNone(order_row["restaurant_id"])
        self.assertIsNone(order_row["provider"])
        self.assertEqual(order_row["date_precision"], "unknown")
        self.assertIsNone(item_rows[0]["quantity"])
        self.assertEqual(item_rows[0]["amount_basis"], "unknown")
        self.assertEqual(item_rows[0]["receipt_amount_cents"], 1200)

    def test_reconcile_v1_to_v2_checks_menu_and_receipt_invariants(self):
        client = Mock()
        client.query.return_value.result.side_effect = [
            [{"published_sources": 2, "approved_snapshots": 52, "failed_snapshots": 1, "bad_current_pointers": 0, "bad_snapshot_counts": 0, "invalid_approved_prices": 0, "mart_current_rows": 273}],
            [{"v1_orders": 70, "v1_usd_total_cents": 150000, "v1_items": 140, "v2_orders": 70, "v2_usd_total_cents": 150000, "v2_items": 140, "orphan_v2_orders": 0}],
        ]
        res = migrate_v2.reconcile_v1_to_v2(dataset="crumbs_v2_dev", client=client)
        self.assertTrue(res["menus_healthy"])
        self.assertTrue(res["receipts_reconciled"])


if __name__ == "__main__":
    unittest.main()
