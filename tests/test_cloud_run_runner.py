"""Unit tests for the Cloud Run Jobs runner (jobs/runner.py) and stage_build.ps1 bundle."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from jobs import runner
from shared.paths import ROOT


class CloudRunRunnerTests(unittest.TestCase):
    def test_select_source_id_uses_task_index_or_explicit_source(self):
        sources = [{"id": "alpha"}, {"id": "beta"}, {"id": "gamma"}]
        self.assertEqual(runner.select_source_id(sources, task_index="1"), "beta")
        self.assertEqual(runner.select_source_id(sources, explicit_source="gamma"), "gamma")
        with self.assertRaises(ValueError):
            runner.select_source_id(sources, task_index="3")
        with self.assertRaises(ValueError):
            runner.select_source_id(sources, explicit_source="missing")

    def test_ingest_uses_cloud_run_env_vars_and_stage_only(self):
        fake_run = MagicMock()
        args = runner.build_parser().parse_args(["ingest"])
        env = {"CLOUD_RUN_TASK_INDEX": "0", "CLOUD_RUN_EXECUTION": "exec-2026-12-23"}
        first_source = runner.enabled_sources()[0]["id"]
        with patch.dict(os.environ, env, clear=False):
            code = runner.run_ingest(args, runner=fake_run)
        self.assertEqual(code, 0)
        cmd = fake_run.call_args.args[0]
        self.assertIn("--source", cmd)
        self.assertIn(first_source, cmd)
        self.assertIn("--batch-id", cmd)
        self.assertIn("exec-2026-12-23", cmd)
        self.assertIn("--stage-only", cmd)
        self.assertIn("crumbs_v2_dev", cmd)

    def test_ingest_replay_omits_batch_id(self):
        fake_run = MagicMock()
        replay_id = "11111111-2222-3333-4444-555555555555"
        first_source = runner.enabled_sources()[0]["id"]
        args = runner.build_parser().parse_args(
            ["ingest", "--source", first_source, "--replay", replay_id]
        )
        code = runner.run_ingest(args, runner=fake_run)
        self.assertEqual(code, 0)
        cmd = fake_run.call_args.args[0]
        self.assertIn("--replay", cmd)
        self.assertIn(replay_id, cmd)
        self.assertNotIn("--batch-id", cmd)

    def test_ingest_refuses_protected_v1_dataset(self):
        first_source = runner.enabled_sources()[0]["id"]
        args = runner.build_parser().parse_args(
            ["ingest", "--source", first_source, "--dataset", "raw", "--batch-id", "b1"]
        )
        with self.assertRaises(ValueError):
            runner.run_ingest(args, runner=MagicMock())

    def test_build_and_publish_serializes_and_isolates_failures(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "dbt" and "snap-bad" in json.dumps(cmd):
                raise subprocess.CalledProcessError(1, cmd)
            return SimpleNamespace(returncode=0)

        args = runner.build_parser().parse_args(
            ["build-and-publish", "--snapshot-id", "snap-bad", "--snapshot-id", "snap-good"]
        )
        code = runner.run_build_and_publish(args, runner=fake_run, client_factory=MagicMock())
        self.assertEqual(code, 1)
        # snap-bad fails dbt so publication must NOT run for it; snap-good still builds + publishes.
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][0], "dbt")
        self.assertTrue(any("snap-bad_try1" in part for part in calls[0]))
        self.assertTrue(any('"enable_v2_models": true' in part for part in calls[0]))
        self.assertEqual(calls[1][0], "dbt")
        self.assertTrue(any("snap-good_try1" in part for part in calls[1]))
        self.assertIn("menu_ingestion.publication", calls[2])
        self.assertIn("snap-good", calls[2])

    def test_retention_forwards_dry_run(self):
        fake_run = MagicMock()
        args = runner.build_parser().parse_args(["retention", "--dry-run"])
        code = runner.run_retention(args, runner=fake_run)
        self.assertEqual(code, 0)
        cmd = fake_run.call_args.args[0]
        self.assertIn("menu_ingestion.retention", cmd)
        self.assertIn("--dry-run", cmd)
        self.assertIn("crumbs_v2_dev", cmd)

    def test_stage_build_script_includes_job_assets_and_blocks_secrets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bundle = Path(tmpdir) / "jobs-bundle"
            res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ROOT / "jobs/stage_build.ps1"),
                    "-OutputPath",
                    str(bundle),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            for required in (
                bundle / "Dockerfile",
                bundle / ".dockerignore",
                bundle / ".gcloudignore",
                bundle / "jobs/requirements.txt",
                bundle / "jobs/runner.py",
                bundle / "menu_ingestion/ingest_menu.py",
                bundle / "menu_ingestion/publication.py",
                bundle / "menu_ingestion/retention.py",
                bundle / "shared/settings.py",
                bundle / "config/sources.json",
                bundle / "sql/setup_v2_tables.sql",
                bundle / "dbt/dbt_project.yml",
                bundle / "dbt/profiles.yml",
                bundle / "dbt/models/v2/mart_current_menu.sql",
                bundle / "dbt/tests/v2_snapshot_counts_reconcile.sql",
            ):
                self.assertTrue(required.exists(), msg=f"Missing staged file: {required}")
            self.assertFalse((bundle / ".env").exists())
            self.assertFalse((bundle / "airflow").exists())
            self.assertFalse((bundle / "frontend").exists())
            self.assertEqual(list(bundle.rglob("__pycache__")), [])


if __name__ == "__main__":
    unittest.main()
