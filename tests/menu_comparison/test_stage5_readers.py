from datetime import date, datetime, timezone
import unittest
from unittest.mock import Mock, patch

from frontend.item_carousel import featured_items
from frontend.landing import load_catalog
from menu_comparison.catalog import configured_sources, get_catalog
from menu_comparison.compare import comparison_rows
from menu_comparison.history import (
    ESTIMATED_LABEL,
    SAME_DAY_LABEL,
    get_historical_menu,
    get_historical_menus,
    select_historical_snapshots,
)
from menu_comparison.repository import get_latest_menus
from menu_comparison.restaurant import restaurant_items, table_rows
import shared.settings as settings


class Stage5CatalogAndComparisonTests(unittest.TestCase):
    def tearDown(self):
        load_catalog.clear()

    def test_get_catalog_routes_v2_through_mart_current_menu(self):
        sources = configured_sources()[:2]
        captured_sql = []

        def fake_query(sql, job_config=None):
            captured_sql.append(sql)
            res = Mock()
            res.result.return_value = [
                {
                    "source_id": sources[0]["id"],
                    "snapshot_id": "snap-1",
                    "observed_name": "Margherita Pizza",
                    "normalized_name": "margherita pizza",
                    "price_cents": 1500,
                    "currency": "USD",
                    "price_kind": "displayed",
                    "options_metadata": None,
                    "category": "Pizzas",
                    "snapshot_status": "approved",
                    "observed_at": datetime(2025, 1, 10, 12, tzinfo=timezone.utc),
                }
            ]
            return res

        client = Mock()
        client.query.side_effect = fake_query
        menus = get_catalog(sources, backend_version="v2", dataset="crumbs_v2_dev", client=client)

        self.assertEqual(len(captured_sql), 1)
        self.assertIn("`hackumass26.crumbs_v2_dev.mart_current_menu`", captured_sql[0])
        self.assertNotIn("raw.menu_observations", captured_sql[0])
        self.assertEqual(len(menus[sources[0]["id"]]), 1)
        self.assertEqual(menus[sources[0]["id"]][0]["item_name"], "Margherita Pizza")
        self.assertEqual(menus[sources[1]["id"]], [])

    def test_get_catalog_respects_dynamic_settings_backend_version(self):
        sources = configured_sources()[:1]
        client = Mock()
        client.query.return_value.result.return_value = []
        with patch.object(settings, "BACKEND_VERSION", "v2"), patch.object(settings, "V2_DATASET", "crumbs_v2_dev"):
            get_catalog(sources, client=client)
        sql = client.query.call_args.args[0]
        self.assertIn("`hackumass26.crumbs_v2_dev.mart_current_menu`", sql)

    def test_get_latest_menus_delegates_in_single_query(self):
        client = Mock()
        client.query.return_value.result.return_value = [
            {
                "source_id": "primo-too",
                "observed_name": "Cheese Pizza (Medium 12\")",
                "price_cents": 1200,
                "currency": "USD",
            },
            {
                "source_id": "primo-too-doordash",
                "observed_name": "Cheese Pizza (Medium 12\")",
                "price_cents": 1100,
                "currency": "USD",
            },
        ]
        menus = get_latest_menus(backend_version="v2", dataset="crumbs_v2_dev", client=client)
        client.query.assert_called_once()
        self.assertEqual(menus["ubereats"][0]["item_name"], "Cheese Pizza (Medium 12\")")
        self.assertEqual(menus["doordash"][0]["price_cents"], 1100)

    def test_unique_normalized_name_retires_curated_size_overrides(self):
        sources = [
            {"id": "primo-too", "provider": "ubereats", "restaurant_id": "primo-too-amherst", "expected_heading": "Primo Too", "fulfillment_mode": "DELIVERY"},
            {"id": "primo-too-doordash", "provider": "doordash", "restaurant_id": "primo-too-amherst", "expected_heading": "Primo Too", "fulfillment_mode": "DELIVERY"},
        ]
        menus = {
            "primo-too": [
                {
                    "source_item_id": "bf99a7ef-0a4e-4e00-b0fe-1ac254f5e407",
                    "observed_name": "Garlic Knots (8 pcs)",
                    "price_cents": 800,
                    "currency": "USD",
                    "price_kind": "displayed",
                    "category": "Appetizers",
                },
                {
                    "source_item_id": "u-cafe",
                    "observed_name": "Café  Sandwich",
                    "price_cents": 1100,
                    "currency": "USD",
                    "price_kind": "displayed",
                    "category": "Sandwiches",
                },
            ],
            "primo-too-doordash": [
                {
                    "source_item_id": "10189302065",
                    "observed_name": "Garlic Knots (8)",
                    "price_cents": 750,
                    "currency": "USD",
                    "price_kind": "displayed",
                    "category": "Appetizers",
                },
                {
                    "source_item_id": "d-cafe",
                    "observed_name": "café sandwich",
                    "price_cents": 1000,
                    "currency": "USD",
                    "price_kind": "displayed",
                    "category": "Sandwiches",
                },
            ],
        }
        items = restaurant_items(sources, menus)
        comparable_items = [i for i in items if i["comparable"]]
        self.assertEqual(len(comparable_items), 1)
        self.assertEqual(comparable_items[0]["normalized_name"], "café sandwich")
        self.assertEqual(comparable_items[0]["category"], "Sandwiches")
        unmatched = [i for i in items if not i["comparable"]]
        self.assertEqual(len(unmatched), 2)

    def test_v2_starting_price_metadata_and_duplicate_names_never_compared(self):
        sources = [
            {"id": p, "provider": p, "restaurant_id": "cafe", "expected_heading": "Cafe", "fulfillment_mode": "DELIVERY"}
            for p in ("ubereats", "doordash")
        ]
        menus = {
            "ubereats": [
                {
                    "source_item_id": "u1",
                    "observed_name": "Custom Bowl",
                    "price_cents": 1200,
                    "currency": "USD",
                    "variant": None,
                    "price_kind": "starting_price",
                    "options_metadata": "options_unverified",
                    "category": "Bowls",
                },
                {
                    "source_item_id": "u2",
                    "observed_name": "Taco",
                    "price_cents": 400,
                    "currency": "USD",
                    "variant": None,
                    "price_kind": "displayed",
                },
            ],
            "doordash": [
                {
                    "source_item_id": "d1",
                    "observed_name": "Custom Bowl",
                    "price_cents": 1000,
                    "currency": "USD",
                    "variant": None,
                    "price_kind": "displayed",
                    "category": "Bowls",
                },
                {
                    "source_item_id": "d2a",
                    "observed_name": "Taco",
                    "price_cents": 350,
                    "currency": "USD",
                    "variant": None,
                    "price_kind": "displayed",
                },
                {
                    "source_item_id": "d2b",
                    "observed_name": "Taco",
                    "price_cents": 500,
                    "currency": "USD",
                    "variant": None,
                    "price_kind": "displayed",
                },
            ],
        }
        items = restaurant_items(sources, menus)
        self.assertFalse(any(i["comparable"] for i in items))
        rows = table_rows(items)
        bowl = next(r for r in rows if r["Item"] == "Custom Bowl")
        self.assertEqual(bowl["Uber Eats"], "$12.00+")
        self.assertEqual(bowl["Comparison"], "Not comparable")
        self.assertIn("starting price/options unverified", bowl["Details"])
        tacos = [i for i in items if i["name"] == "Taco"]
        self.assertEqual(len(tacos), 3)
        self.assertTrue(any("Ambiguous duplicate" in t["basis"] for t in tacos))
        self.assertEqual(featured_items(sources, menus), [])

        comp_bowl = comparison_rows({"name": "Custom Bowl", "normalized_name": "custom bowl"}, menus)
        self.assertEqual(comp_bowl[0]["price"], "Unavailable")
        self.assertEqual(comp_bowl[0]["difference"], "Not comparable")
        comp_taco = comparison_rows({"name": "Taco", "normalized_name": "taco"}, menus)
        self.assertEqual(comp_taco[1]["price"], "Unavailable")
        self.assertEqual(comp_taco[0]["difference"], "Not comparable")

    def test_landing_cache_invalidates_when_backend_scope_changes(self):
        sources = configured_sources()[:1]
        load_catalog.clear()
        with patch("frontend.landing.get_catalog", return_value={sources[0]["id"]: []}) as mocked:
            with patch.object(settings, "BACKEND_VERSION", "v1"), patch.object(settings, "RAW_DATASET", "raw"):
                load_catalog(sources)
                load_catalog(sources)
                self.assertEqual(mocked.call_count, 1)
            with patch.object(settings, "BACKEND_VERSION", "v2"), patch.object(settings, "V2_DATASET", "crumbs_v2_dev"):
                load_catalog(sources)
                self.assertEqual(mocked.call_count, 2)
            with patch.object(settings, "BACKEND_VERSION", "v2"), patch.object(settings, "V2_DATASET", "crumbs_v2_staging"):
                load_catalog(sources)
                self.assertEqual(mocked.call_count, 3)


class Stage5HistoricalSelectionTests(unittest.TestCase):
    def _snap(self, snapshot_id, provider, observed_at, *, status="approved", mode="DELIVERY", currency="USD", restaurant="primo-too-amherst", expired_at=None):
        return {
            "snapshot_id": snapshot_id,
            "raw_run_id": f"raw-{snapshot_id}",
            "source_id": f"{restaurant}-{provider}",
            "restaurant_id": restaurant,
            "provider": provider,
            "provider_store_id": f"store-{provider}",
            "fulfillment_mode": mode,
            "currency": currency,
            "source_url": f"https://example.com/{provider}",
            "observed_at": observed_at,
            "approved_at": observed_at,
            "status": status,
            "expired_at": expired_at,
        }

    def test_date_only_ny_timezone_boundary_and_same_day_latest_capture(self):
        candidates = [
            # 02:00 UTC Nov 19 == 21:00 EST Nov 18
            self._snap("ue-late-ny-nov18", "ubereats", datetime(2026, 11, 19, 2, 0, tzinfo=timezone.utc)),
            # 14:00 UTC Nov 18 == 09:00 EST Nov 18
            self._snap("ue-early-ny-nov18", "ubereats", datetime(2026, 11, 18, 14, 0, tzinfo=timezone.utc)),
            # Non-approved or expired snapshots closer/newer must be ignored
            self._snap("dd-staged", "doordash", datetime(2026, 11, 18, 18, 0, tzinfo=timezone.utc), status="staged"),
            self._snap("dd-superseded", "doordash", datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc), status="superseded"),
            self._snap("dd-expired", "doordash", datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc), expired_at=datetime(2026, 11, 25, tzinfo=timezone.utc)),
            # Future snapshot only for DoorDash (7 days later -> eligible, labeled estimated)
            self._snap("dd-nov25", "doordash", datetime(2026, 11, 25, 17, 0, tzinfo=timezone.utc)),
        ]
        orders = [{"order_id": "ord-1", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 11, 18), "date_precision": "date"}]
        result = select_historical_snapshots(orders, candidates)["ord-1"]
        self.assertTrue(result["eligible"])
        self.assertEqual(result["providers"]["ubereats"]["snapshot_id"], "ue-late-ny-nov18")
        self.assertEqual(result["providers"]["ubereats"]["day_gap"], 0)
        self.assertEqual(result["providers"]["ubereats"]["freshness_label"], SAME_DAY_LABEL)
        self.assertFalse(result["providers"]["ubereats"]["is_future"])

        self.assertEqual(result["providers"]["doordash"]["snapshot_id"], "dd-nov25")
        self.assertEqual(result["providers"]["doordash"]["day_gap"], 7)
        self.assertTrue(result["providers"]["doordash"]["is_future"])
        self.assertEqual(result["providers"]["doordash"]["freshness_label"], ESTIMATED_LABEL)
        self.assertEqual(result["freshness_summary"], ESTIMATED_LABEL)

    def test_equidistant_tie_breaking_date_and_timestamp_modes(self):
        candidates = [
            # Equidistant date ties around Nov 18: Nov 16 (-2d) vs Nov 20 (+2d)
            self._snap("ue-nov16-am", "ubereats", datetime(2026, 11, 16, 14, 0, tzinfo=timezone.utc)),
            self._snap("ue-nov16-pm", "ubereats", datetime(2026, 11, 16, 22, 0, tzinfo=timezone.utc)),
            self._snap("ue-nov20", "ubereats", datetime(2026, 11, 20, 17, 0, tzinfo=timezone.utc)),
            # Equidistant instant ties around Nov 18 17:00 UTC: 15:00 UTC (-2h) vs 19:00 UTC (+2h)
            self._snap("dd-1500", "doordash", datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)),
            self._snap("dd-1900", "doordash", datetime(2026, 11, 18, 19, 0, tzinfo=timezone.utc)),
        ]
        date_res = select_historical_snapshots(
            [{"order_id": "d", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 11, 18), "date_precision": "date"}],
            candidates,
        )["d"]
        # Earlier equidistant date (Nov 16 beats Nov 20), latest capture within Nov 16
        self.assertEqual(date_res["providers"]["ubereats"]["snapshot_id"], "ue-nov16-pm")
        self.assertEqual(date_res["providers"]["ubereats"]["day_gap"], -2)

        ts_res = select_historical_snapshots(
            [{"order_id": "t", "restaurant_id": "primo-too-amherst", "order_at": datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc), "date_precision": "timestamp"}],
            candidates,
        )["t"]
        # Earlier equidistant instant (-7200s beats +7200s)
        self.assertEqual(ts_res["providers"]["doordash"]["snapshot_id"], "dd-1500")
        self.assertEqual(ts_res["providers"]["doordash"]["seconds_gap"], -7200)
        self.assertEqual(ts_res["providers"]["doordash"]["freshness_label"], SAME_DAY_LABEL)

    def test_context_prefers_delivery_and_never_mixes_pickup_with_delivery(self):
        candidates = [
            self._snap("ue-del", "ubereats", datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc), mode="DELIVERY"),
            self._snap("dd-pick", "doordash", datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc), mode="PICKUP"),
        ]
        res = select_historical_snapshots(
            [{"order_id": "o1", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 11, 18)}],
            candidates,
        )["o1"]
        self.assertEqual(res["fulfillment_mode"], "DELIVERY")
        self.assertEqual(res["providers"]["ubereats"]["snapshot_id"], "ue-del")
        self.assertIsNone(res["providers"]["doordash"])

        pickup_res = select_historical_snapshots(
            [{"order_id": "o2", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 11, 18), "fulfillment_mode": "PICKUP"}],
            candidates,
        )["o2"]
        self.assertEqual(pickup_res["fulfillment_mode"], "PICKUP")
        self.assertIsNone(pickup_res["providers"]["ubereats"])
        self.assertEqual(pickup_res["providers"]["doordash"]["snapshot_id"], "dd-pick")

    def test_unknown_order_date_or_restaurant_never_substitutes_defaults(self):
        orders = [
            {"order_id": "no-rest", "restaurant_id": None, "order_date": date(2026, 11, 18)},
            {"order_id": "no-date", "restaurant_id": "primo-too-amherst", "order_date": None, "date_precision": "unknown"},
            {"order_id": "cad", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 11, 18), "currency": "CAD"},
        ]
        client = Mock()
        result = get_historical_menus(orders, client=client)
        client.query.assert_not_called()
        self.assertEqual(result["no-rest"]["reason"], "missing_restaurant_id")
        self.assertEqual(result["no-date"]["reason"], "missing_order_date")
        self.assertEqual(result["cad"]["reason"], "unsupported_currency")

    def test_batched_warehouse_lookup_uses_two_queries_for_many_orders(self):
        orders = [
            {"order_id": "ord-1", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 11, 18)},
            {"order_id": "ord-2", "restaurant_id": "primo-too-amherst", "order_date": date(2026, 12, 8)},
            {"order_id": "ord-3", "restaurant_id": "bad-restaurant", "order_date": date(2026, 11, 18)},
        ]
        header_rows = [
            self._snap("snap-nov18-ue", "ubereats", datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)),
            self._snap("snap-nov18-dd", "doordash", datetime(2026, 11, 18, 17, 5, tzinfo=timezone.utc)),
            self._snap("snap-dec08-ue", "ubereats", datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc)),
        ]
        price_rows = [
            {"snapshot_id": "snap-nov18-ue", "observation_id": "o1", "menu_item_id": "m1", "observed_name": "Burger", "normalized_name": "burger", "price_cents": 1000, "currency": "USD", "price_kind": "displayed"},
            {"snapshot_id": "snap-nov18-dd", "observation_id": "o2", "menu_item_id": "m2", "observed_name": "Burger", "normalized_name": "burger", "price_cents": 1100, "currency": "USD", "price_kind": "displayed"},
            {"snapshot_id": "snap-dec08-ue", "observation_id": "o3", "menu_item_id": "m1", "observed_name": "Burger", "normalized_name": "burger", "price_cents": 1200, "currency": "USD", "price_kind": "displayed"},
        ]

        call_sql = []

        def fake_query(sql, job_config=None):
            call_sql.append(sql)
            res = Mock()
            res.result.return_value = header_rows if "FROM `hackumass26.crumbs_v2_dev.menu_snapshots`" in sql else price_rows
            return res

        client = Mock()
        client.query.side_effect = fake_query
        res = get_historical_menus(orders, client=client, dataset="crumbs_v2_dev")

        self.assertEqual(client.query.call_count, 2)
        self.assertIn("menu_snapshots", call_sql[0])
        self.assertNotIn("current_menus", call_sql[0])
        self.assertIn("fact_menu_prices", call_sql[1])
        self.assertEqual(res["ord-1"]["freshness_summary"], SAME_DAY_LABEL)
        self.assertEqual(res["ord-1"]["providers"]["ubereats"]["items"][0]["price_cents"], 1000)
        self.assertEqual(res["ord-2"]["providers"]["ubereats"]["items"][0]["price_cents"], 1200)
        self.assertEqual(res["ord-2"]["providers"]["doordash"]["snapshot_id"], "snap-nov18-dd")
        self.assertEqual(res["ord-2"]["providers"]["doordash"]["freshness_label"], ESTIMATED_LABEL)

        single = get_historical_menu(orders[0], include_items=False, client=client, dataset="crumbs_v2_dev")
        self.assertEqual(single["providers"]["ubereats"]["snapshot_id"], "snap-nov18-ue")


if __name__ == "__main__":
    unittest.main()
