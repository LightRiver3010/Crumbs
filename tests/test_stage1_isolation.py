import re
import unittest

from shared.paths import ROOT
from shared import settings


class Stage1IsolationTests(unittest.TestCase):
    def test_identifier_validation_blocks_injection(self):
        self.assertEqual(settings.validate_identifier("crumbs_v2_dev"), "crumbs_v2_dev")
        self.assertEqual(settings.validate_project_id("hackumass26"), "hackumass26")
        for bad in ("", "crumbs_v2_dev; DROP TABLE x", "raw.menu", "bad name", "`raw`", "a" * 129):
            with self.assertRaises(ValueError):
                settings.validate_identifier(bad)
        for bad_proj in ("", "hackumass26; SELECT 1", "Bad_Project", "abc"):
            with self.assertRaises(ValueError):
                settings.validate_project_id(bad_proj)

    def test_dev_isolation_blocks_legacy_v1_datasets(self):
        for protected in ("raw", "RAW", "receipts", "analytics", "benchmarks", "benchmark_staging"):
            with self.assertRaises(ValueError):
                settings.assert_dev_isolated(protected)
        self.assertEqual(settings.assert_dev_isolated("crumbs_v2_dev"), "crumbs_v2_dev")

    def test_table_ref_respects_backend_and_role(self):
        self.assertEqual(
            settings.table_ref("menu_observations", role="raw", backend_version="v1"),
            "`hackumass26.raw.menu_observations`",
        )
        self.assertEqual(
            settings.table_ref("fact_menu_prices", role="v2", backend_version="v2"),
            "`hackumass26.crumbs_v2_dev.fact_menu_prices`",
        )

    def test_v2_ddl_and_seed_render_without_legacy_datasets(self):
        expected_tables = (
            "dim_restaurants",
            "dim_menu_items",
            "menu_snapshots",
            "menu_price_candidates",
            "fact_menu_prices",
            "current_menus",
            "ingestion_attempts",
            "snapshot_expiry_ledger",
            "raw_deletion_queue",
            "upload_extractions",
            "fact_orders",
            "fact_order_items",
            "upload_orders",
            "comparison_results",
        )
        ddl = settings.render_sql(ROOT / "sql/setup_v2_tables.sql", dev_only=True)
        seed = settings.render_sql(ROOT / "sql/seed_v2_synthetic.sql", dev_only=True)
        for table in expected_tables:
            self.assertIn(f"`hackumass26.crumbs_v2_dev.{table}`", ddl)
        for seeded in (
            "dim_restaurants",
            "dim_menu_items",
            "menu_snapshots",
            "fact_menu_prices",
            "current_menus",
            "upload_extractions",
            "fact_orders",
            "upload_orders",
            "fact_order_items",
        ):
            self.assertIn(f"`hackumass26.crumbs_v2_dev.{seeded}`", seed)
        for rendered in (ddl, seed):
            for legacy in (".raw.", ".receipts.", ".analytics."):
                self.assertNotIn(legacy, rendered)
        with self.assertRaises(ValueError):
            settings.render_sql(ROOT / "sql/setup_v2_tables.sql", dataset="raw", dev_only=True)

    def test_dbt_dev_isolation_and_schema_macro(self):
        profiles = (ROOT / "dbt/profiles.yml").read_text(encoding="utf-8")
        project = (ROOT / "dbt/dbt_project.yml").read_text(encoding="utf-8")
        sources = (ROOT / "dbt/models/staging/_sources.yml").read_text(encoding="utf-8")
        macro = (ROOT / "dbt/macros/generate_schema_name.sql").read_text(encoding="utf-8")
        self.assertIn("v2_dev:", profiles)
        self.assertIn("crumbs_v2_dev", profiles)
        self.assertIn('macro-paths: ["macros"]', project)
        self.assertIn("v2_dataset: crumbs_v2_dev", project)
        self.assertIn("name: crumbs_v2", sources)
        self.assertIn("DBT_V2_DATASET", sources)
        self.assertIn("target.name == 'v2_dev'", macro)
        self.assertIn("{{ default_schema }}", macro)

    def test_diagnostic_scripts_have_no_hardcoded_raw_dataset(self):
        for rel in (
            "menu_ingestion/tools/compare_doordash_no_js.py",
            "menu_ingestion/tools/compare_primo_no_js.py",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"`hackumass26\.raw\.", text))
            self.assertIn("table_ref(", text)

    def test_storage_design_doc_exists_with_contracts_and_example(self):
        doc = (ROOT / "docs/storage-design.md").read_text(encoding="utf-8")
        for keyword in (
            "crumbs_v2_dev",
            "name_key",
            "amount_basis",
            "snap_nov18_ue",
            "ord_1",
            "snapshot_expiry_ledger",
        ):
            self.assertIn(keyword, doc)


if __name__ == "__main__":
    unittest.main()
