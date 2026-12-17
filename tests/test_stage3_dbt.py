"""Stage 3 dbt contract tests: Jinja compilation, snapshot scoping, schema macro, and visibility gates."""
from types import SimpleNamespace
import unittest

import jinja2

from shared.paths import ROOT


class _CompilerError(RuntimeError):
    pass


def _render_dbt_sql(rel_path, *, target_name="v2_dev", target_schema="crumbs_v2_dev", is_inc=True, vars_map=None):
    vars_map = dict(vars_map or {})
    text = (ROOT / rel_path).read_text(encoding="utf-8")
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)

    class _Exceptions:
        @staticmethod
        def raise_compiler_error(msg):
            raise _CompilerError(msg)

    def config(**kwargs):
        return ""

    def var(name, default=None):
        return vars_map.get(name, default)

    def source(src_name, tbl_name):
        return f"`hackumass26.crumbs_v2_dev.{tbl_name}`"

    def ref(model_name):
        return f"`hackumass26.crumbs_v2_dev.{model_name}`"

    return env.from_string(text).render(
        config=config,
        var=var,
        source=source,
        ref=ref,
        is_incremental=lambda: is_inc,
        execute=True,
        target=SimpleNamespace(name=target_name, schema=target_schema),
        this="`hackumass26.crumbs_v2_dev.this_model`",
        exceptions=_Exceptions(),
    )


class Stage3DbtTests(unittest.TestCase):
    def test_generate_schema_name_maps_v2_dev_to_single_dataset(self):
        macro_text = (ROOT / "dbt/macros/generate_schema_name.sql").read_text(encoding="utf-8")
        env = jinja2.Environment()
        mod_v2 = env.from_string(macro_text).make_module({
            "target": SimpleNamespace(name="v2_dev", schema="crumbs_v2_dev"),
            "var": lambda k, d=None: d,
        })
        self.assertEqual(mod_v2.generate_schema_name("staging", None).strip(), "crumbs_v2_dev")
        self.assertEqual(mod_v2.generate_schema_name("analytics", None).strip(), "crumbs_v2_dev")

        mod_prod = env.from_string(macro_text).make_module({
            "target": SimpleNamespace(name="production", schema="analytics"),
            "var": lambda k, d=None: d,
        })
        self.assertEqual(mod_prod.generate_schema_name("staging", None).strip(), "staging")
        self.assertEqual(mod_prod.generate_schema_name("analytics", None).strip(), "analytics")

    def test_staging_view_stays_independent_of_runtime_snapshot_id(self):
        rendered_a = _render_dbt_sql("dbt/models/staging/stg_v2_menu_candidates.sql", vars_map={"snapshot_id": "snap_999"})
        rendered_b = _render_dbt_sql("dbt/models/staging/stg_v2_menu_candidates.sql", vars_map={})
        self.assertEqual(rendered_a, rendered_b)
        self.assertNotIn("snap_999", rendered_a)
        self.assertIn("snapshot_expiry_ledger", rendered_a)
        self.assertIn("menu_price_candidates", rendered_a)

    def test_incremental_fact_and_dim_scope_by_snapshot_and_block_bad_full_refresh(self):
        for path in ("dbt/models/v2/dim_menu_items.sql", "dbt/models/v2/fact_menu_prices.sql"):
            inc_scoped = _render_dbt_sql(path, is_inc=True, vars_map={"snapshot_id": "snap_123"})
            self.assertIn("snapshot_id = 'snap_123'", inc_scoped)

            inc_unscoped = _render_dbt_sql(path, is_inc=True, vars_map={})
            self.assertNotIn("snapshot_id = '", inc_unscoped)

            full_all = _render_dbt_sql(path, is_inc=False, vars_map={})
            self.assertNotIn("snapshot_id = '", full_all)

            with self.assertRaises(_CompilerError):
                _render_dbt_sql(path, is_inc=False, vars_map={"snapshot_id": "snap_123"})

            with self.assertRaises(_CompilerError):
                _render_dbt_sql(path, is_inc=True, vars_map={"snapshot_id": "snap_123'; DROP TABLE x"})

    def test_mart_current_menu_uses_pointer_and_hides_unapproved_or_expired(self):
        rendered = _render_dbt_sql("dbt/models/v2/mart_current_menu.sql")
        self.assertIn("current_menus", rendered)
        self.assertIn("s.status = 'approved'", rendered)
        self.assertIn("e.snapshot_id is null", rendered)
        self.assertNotIn("row_number()", rendered.lower())

    def test_snapshot_scoped_singular_tests_render_cleanly(self):
        for test_path in (
            "dbt/tests/v2_snapshot_counts_reconcile.sql",
            "dbt/tests/v2_snapshot_prices_valid.sql",
            "dbt/tests/v2_current_menus_only_approved.sql",
        ):
            scoped = _render_dbt_sql(test_path, vars_map={"snapshot_id": "snap_abc"})
            unscoped = _render_dbt_sql(test_path, vars_map={})
            self.assertTrue(scoped.strip())
            self.assertTrue(unscoped.strip())
            if "current_menus" not in test_path:
                self.assertIn("snap_abc", scoped)
                self.assertNotIn("snap_abc", unscoped)

    def test_v2_schema_yml_scopes_fact_tests_and_disables_v1_tests_on_v2_dev(self):
        v2_schema = (ROOT / "dbt/models/v2/schema.yml").read_text(encoding="utf-8")
        stg_schema = (ROOT / "dbt/models/staging/schema.yml").read_text(encoding="utf-8")
        mart_schema = (ROOT / "dbt/models/marts/schema.yml").read_text(encoding="utf-8")
        self.assertIn("mart_current_menu", v2_schema)
        self.assertIn("snapshot_id", v2_schema)
        self.assertIn("target.name != 'v2_dev'", stg_schema)
        self.assertIn("target.name != 'v2_dev'", mart_schema)


if __name__ == "__main__":
    unittest.main()
