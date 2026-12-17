"""Stage 4 tests: independent Airflow source chains, XCom IDs, lock serialization, cleanup DAG, and stage.ps1 bundle."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from shared.locks import warehouse_mutation_lock
from shared.paths import ROOT


class _FakeTask:
    def __init__(self, task_id, **kwargs):
        self.task_id = task_id
        self.kwargs = kwargs
        self.downstream = []
        self.upstream = []

    def __rshift__(self, other):
        self.downstream.append(other)
        other.upstream.append(self)
        return other


class _FakeDAG:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.tasks = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _load_dag_module(rel_path, name, env_overrides=None):
    created_tasks = []
    created_dags = []

    class RecordingPythonOperator(_FakeTask):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created_tasks.append(("python", self))

    class RecordingBashOperator(_FakeTask):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created_tasks.append(("bash", self))

    class RecordingDAG(_FakeDAG):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created_dags.append(self)

    airflow_mod = ModuleType("airflow")
    airflow_mod.DAG = RecordingDAG
    models_mod = ModuleType("airflow.models")
    models_mod.Variable = SimpleNamespace(get=lambda key, default_var=None: default_var)
    ops_mod = ModuleType("airflow.operators")
    bash_mod = ModuleType("airflow.operators.bash")
    bash_mod.BashOperator = RecordingBashOperator
    py_mod = ModuleType("airflow.operators.python")
    py_mod.PythonOperator = RecordingPythonOperator

    fake_modules = {
        "airflow": airflow_mod,
        "airflow.models": models_mod,
        "airflow.operators": ops_mod,
        "airflow.operators.bash": bash_mod,
        "airflow.operators.python": py_mod,
    }
    env = {"DELIVERY_PROJECT_ROOT": str(ROOT), **(env_overrides or {})}
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, fake_modules), patch.dict(os.environ, env):
        spec.loader.exec_module(mod)
    return mod, created_dags, created_tasks


class Stage4AirflowTests(unittest.TestCase):
    def test_ingestion_dag_builds_independent_per_source_chains_with_xcom_and_pool(self):
        mod, dags, tasks = _load_dag_module("airflow/dags/menu_ingestion.py", "test_dag_ingestion")
        self.assertEqual(len(dags), 1)
        enabled = mod.enabled_sources()
        self.assertGreater(len(enabled), 1)
        self.assertEqual(len(tasks), len(enabled) * 3)

        by_id = {task.task_id: task for _, task in tasks}
        for source in enabled:
            safe = source["id"].replace("-", "_")
            ingest = by_id[f"ingest_{safe}"]
            dbt_task = by_id[f"dbt_build_test_{safe}"]
            publish = by_id[f"publish_{safe}"]

            self.assertEqual(ingest.downstream, [dbt_task])
            self.assertEqual(dbt_task.downstream, [publish])
            self.assertEqual(publish.downstream, [])
            self.assertNotEqual(dbt_task.kwargs.get("trigger_rule"), "all_done")
            self.assertNotEqual(publish.kwargs.get("trigger_rule"), "all_done")

            self.assertEqual(dbt_task.kwargs.get("pool"), "crumbs_warehouse_mutation")
            self.assertEqual(publish.kwargs.get("pool"), "crumbs_warehouse_mutation")
            cmd = dbt_task.kwargs["bash_command"]
            self.assertIn(f"/tmp/delivery-dbt-target/{safe}/", cmd)
            self.assertIn(f"/tmp/delivery-dbt-logs/{safe}/", cmd)
            self.assertIn("xcom_pull", cmd)
            self.assertIn("snapshot_id", cmd)

    def test_ingestion_and_publish_callables_pass_run_and_snapshot_ids(self):
        mod, _, _ = _load_dag_module("airflow/dags/menu_ingestion.py", "test_dag_callables")
        ti = MagicMock()
        ti.xcom_pull.side_effect = lambda task_ids, key: "snap-xyz" if key == "snapshot_id" else "crumbs_v2_dev"
        ctx = {"dag_run": SimpleNamespace(run_id="scheduled__2026-12-11"), "ti": ti}

        with patch.object(mod.subprocess, "run") as run_proc:
            result = mod.run_source_stage("primo-too", "ubereats", **ctx)
        cmd = run_proc.call_args.args[0]
        self.assertIn("--stage-only", cmd)
        self.assertIn("--backend", cmd)
        self.assertIn("v2", cmd)
        self.assertEqual(ti.xcom_push.call_count, 3)
        self.assertEqual(result["snapshot_id"], ti.xcom_push.call_args_list[1].kwargs["value"])

        with patch.object(mod.subprocess, "run") as run_pub:
            mod.run_source_publish("primo-too", "ingest_primo_too", **ctx)
        pub_cmd = run_pub.call_args.args[0]
        self.assertIn("menu_ingestion.publication", pub_cmd)
        self.assertIn("snap-xyz", pub_cmd)
        self.assertIn("fact_menu_prices", pub_cmd)

    def test_retention_cleanup_dag_is_separate_and_uses_shared_warehouse_pool(self):
        mod, dags, tasks = _load_dag_module("airflow/dags/menu_retention_cleanup.py", "test_dag_cleanup")
        self.assertEqual(len(dags), 1)
        self.assertEqual(dags[0].kwargs["dag_id"], "delivery_menu_retention_cleanup")
        self.assertEqual(len(tasks), 1)
        _, cleanup_task = tasks[0]
        self.assertEqual(cleanup_task.kwargs["pool"], "crumbs_warehouse_mutation")

        with patch.object(mod.subprocess, "run") as run_clean:
            mod.run_retention_cleanup()
        cmd = run_clean.call_args.args[0]
        self.assertIn("menu_ingestion.retention", cmd)
        self.assertIn("crumbs_v2_dev", cmd)

    def test_warehouse_mutation_lock_acquires_and_releases(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"CRUMBS_LOCK_DIR": tmpdir}):
            with warehouse_mutation_lock("test_lock") as path:
                self.assertTrue(path.exists())

    def test_composer_stage_script_packages_dags_modules_sql_tests_and_dbt_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bundle = Path(tmpdir) / "bundle"
            res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ROOT / "airflow/composer/stage.ps1"),
                    "-OutputPath",
                    str(bundle),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            dags_dir = bundle / "dags"
            project_dir = dags_dir / "project"
            for required in (
                dags_dir / "menu_ingestion.py",
                dags_dir / "menu_retention_cleanup.py",
                project_dir / "menu_ingestion/validation.py",
                project_dir / "menu_ingestion/publication.py",
                project_dir / "shared/settings.py",
                project_dir / "shared/locks.py",
                project_dir / "config/sources.json",
                project_dir / "sql/setup_v2_tables.sql",
                project_dir / "sql/seed_v2_synthetic.sql",
                project_dir / "dbt/dbt_project.yml",
                project_dir / "dbt/profiles.yml",
                project_dir / "dbt/macros/generate_schema_name.sql",
                project_dir / "dbt/models/v2/mart_current_menu.sql",
                project_dir / "dbt/tests/v2_snapshot_counts_reconcile.sql",
                project_dir / "tests/test_stage1_isolation.py",
                project_dir / "tests/menu_ingestion/test_stage2_pipeline.py",
                project_dir / "tests/test_stage3_dbt.py",
                project_dir / ".airflowignore",
            ):
                self.assertTrue(required.exists(), msg=f"Missing packaged artifact: {required}")
            self.assertFalse((project_dir / ".env").exists())
            self.assertEqual(list(project_dir.rglob("__pycache__")), [])


if __name__ == "__main__":
    unittest.main()
