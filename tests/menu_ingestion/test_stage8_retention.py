from datetime import date, datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

from menu_ingestion import retention
from shared.storage import delete_s3_uri_all_versions, parse_s3_uri


class Stage8RetentionPolicyTests(unittest.TestCase):
    def _snap(self, sid, raw_run_id, source_id, observed_at, *, status="approved", approved_at=None):
        return {
            "snapshot_id": sid,
            "raw_run_id": raw_run_id,
            "source_id": source_id,
            "observed_at": observed_at,
            "approved_at": approved_at or observed_at,
            "status": status,
        }

    def test_retains_latest_two_weekly_ny_and_current_pointer_and_shares_raw_run(self):
        as_of = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
        rows = [
            # Old paused source (>6 months old) must STILL keep latest 2 + current pointer
            self._snap("old-pinned", "run-old-pin", "paused-src", datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)),
            self._snap("old-latest-1", "run-old-1", "paused-src", datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)),
            self._snap("old-latest-2", "run-old-2", "paused-src", datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)),
            self._snap("old-pruned", "run-old-prune", "paused-src", datetime(2025, 11, 1, 12, 0, tzinfo=timezone.utc)),

            # Active source NY Monday-start weekly checks (as_of 2026-12-13 -> 6mo cutoff 2026-06-13):
            self._snap("too-old-weekly", "run-too-old", "active-src", datetime(2026, 6, 1, 17, 0, tzinfo=timezone.utc)),
            # Week of Nov 30 (Nov 30..Dec 6): 2026-12-07T04:00Z == 2026-12-06 23:00 EST Sunday wins over Dec 1
            self._snap("ny-nov30-early", "run-nov30", "active-src", datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)),
            self._snap("ny-sun-night", "run-sun", "active-src", datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc)),
            # Week of Dec 7 (Dec 7..Dec 13): 2026-12-08T04:00Z == 2026-12-07 23:00 EST Monday is superseded within week by Dec 13
            self._snap("ny-mon-earlier", "run-shared", "active-src", datetime(2026, 12, 8, 4, 0, tzinfo=timezone.utc)),
            # Top 2 latest for active-src (Dec 13 is also week-of-Dec-7 winner)
            self._snap("recent-2", "run-r2", "active-src", datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc)),
            self._snap("recent-1", "run-shared", "active-src", datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc)),

            # Non-approved failed revision within 7-day diagnostic window stays, >7d pruned
            self._snap("fail-fresh", "run-fail-new", "active-src", datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc), status="failed"),
            self._snap("fail-stale", "run-fail-old", "active-src", datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc), status="failed"),
        ]
        plan = retention.compute_retention_plan(rows, current_snapshot_ids={"old-pinned"}, as_of=as_of)
        kept = {r["snapshot_id"]: r["decision_reason"] for r in plan["keep"]}
        pruned = {r["snapshot_id"]: r["decision_reason"] for r in plan["prune"]}

        self.assertEqual(kept["old-pinned"], "current_menus_pointer")
        self.assertEqual(kept["old-latest-1"], "latest_approved_per_source")
        self.assertEqual(kept["old-latest-2"], "latest_approved_per_source")
        self.assertIn("old-pruned", pruned)

        self.assertIn("too-old-weekly", pruned)
        self.assertEqual(kept["ny-sun-night"], "weekly_approved_within_window")
        self.assertIn("ny-nov30-early", pruned)
        self.assertEqual(kept["recent-1"], "latest_approved_per_source")
        self.assertEqual(kept["recent-2"], "latest_approved_per_source")
        self.assertIn("ny-mon-earlier", pruned)

        self.assertEqual(kept["fail-fresh"], "diagnostic_grace_window")
        self.assertIn("fail-stale", pruned)

        # Shared raw_run_id (`run-shared`) is used by kept `recent-1`, so it MUST NOT be queued for S3 deletion!
        self.assertIn("run-shared", plan["retained_raw_runs"])
        self.assertNotIn("run-shared", plan["queue_raw_runs"])
        self.assertIn("run-old-prune", plan["queue_raw_runs"])
        self.assertIn("run-too-old", plan["queue_raw_runs"])
        self.assertIn("run-fail-old", plan["queue_raw_runs"])


class Stage8S3VersioningAndCycleTests(unittest.TestCase):
    def test_parse_s3_uri_and_versioned_delete_handles_versions_and_markers(self):
        with self.assertRaises(ValueError):
            parse_s3_uri("s3://my-bucket/")
        with self.assertRaises(ValueError):
            parse_s3_uri("https://example.com/a.png")

        s3 = Mock()
        ver_paginator = Mock()
        ver_paginator.paginate.return_value = [
            {
                "Versions": [
                    {"Key": "private/receipts/s1/u1.png", "VersionId": "v2"},
                    {"Key": "private/receipts/s1/u1.png", "VersionId": "v1"},
                    # Same string prefix neighbor MUST NOT be matched when is_prefix=False
                    {"Key": "private/receipts/s1/u1.png.bak", "VersionId": "v9"},
                ],
                "DeleteMarkers": [
                    {"Key": "private/receipts/s1/u1.png", "VersionId": "dm1"},
                ],
            }
        ]
        s3.get_paginator.return_value = ver_paginator
        s3.delete_objects.return_value = {"Deleted": [{}, {}, {}]}

        count = delete_s3_uri_all_versions("s3://bucket/private/receipts/s1/u1.png", s3_client=s3, is_prefix=False)
        self.assertEqual(count, 3)
        deleted_objs = s3.delete_objects.call_args.kwargs["Delete"]["Objects"]
        self.assertEqual(
            deleted_objs,
            [
                {"Key": "private/receipts/s1/u1.png", "VersionId": "v2"},
                {"Key": "private/receipts/s1/u1.png", "VersionId": "v1"},
                {"Key": "private/receipts/s1/u1.png", "VersionId": "dm1"},
            ],
        )

    def test_prefix_delete_respects_directory_boundary(self):
        s3 = Mock()
        ver_paginator = Mock()
        ver_paginator.paginate.return_value = [
            {
                "Versions": [
                    {"Key": "menus/src/run1/response.html", "VersionId": "v1"},
                    {"Key": "menus/src/run1/manifest.json", "VersionId": "v1"},
                    {"Key": "menus/src/run10/response.html", "VersionId": "v1"},
                ]
            }
        ]
        s3.get_paginator.return_value = ver_paginator
        s3.delete_objects.return_value = {}
        count = delete_s3_uri_all_versions("s3://bucket/menus/src/run1", s3_client=s3, is_prefix=True)
        self.assertEqual(count, 2)

    def test_run_retention_cycle_blocks_legacy_datasets_and_handles_dry_run(self):
        with self.assertRaises(ValueError):
            retention.run_retention_cycle(dataset="raw")
        with self.assertRaises(ValueError):
            retention.run_retention_cycle(dataset="receipts")

        client = Mock()
        client.query.return_value.result.return_value = [
            {"snapshot_id": "s1", "retain": True},
            {"snapshot_id": "s2", "retain": False},
        ]
        res = retention.run_retention_cycle(dataset="crumbs_v2_dev", dry_run=True, client=client)
        self.assertEqual(res["mode"], "dry_run")
        self.assertEqual(res["retain_count"], 1)
        self.assertEqual(res["prune_snapshot_ids"], ["s2"])
        client.query.assert_called_once()
        self.assertIn("`hackumass26.crumbs_v2_dev.menu_snapshots`", client.query.call_args.args[0])

    def test_purge_receipt_images_uses_confirmation_and_preserves_orders(self):
        client = Mock()
        client.query.return_value.result.side_effect = [
            [
                {
                    "session_id": "s1",
                    "upload_id": "u-conf",
                    "image_uri": "s3://bucket/private/receipts/s1/u-conf.png",
                    "uploaded_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                    "confirmed_at": datetime(2026, 12, 9, tzinfo=timezone.utc),
                },
                {
                    "session_id": "s1",
                    "upload_id": "u-fail",
                    "image_uri": "s3://bucket/private/receipts/s1/u-fail.png",
                    "uploaded_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
                    "confirmed_at": None,
                },
            ],
            [],
            [],
        ]
        with patch("menu_ingestion.retention.delete_s3_uri_all_versions", side_effect=[2, RuntimeError("S3 timeout")]):
            out = retention.purge_expired_receipt_images(client, "crumbs_v2_dev", s3_client=Mock())
        self.assertEqual(out, {"candidates": 2, "deleted": 1, "failed": 1, "versions_removed": 2})
        select_sql = client.query.call_args_list[0].args[0]
        self.assertIn("confirmed_at IS NOT NULL", select_sql)
        self.assertNotIn("fact_orders", select_sql)
        update_ok_sql = client.query.call_args_list[1].args[0]
        self.assertIn("image_delete_status = 'deleted'", update_ok_sql)
        update_fail_sql = client.query.call_args_list[2].args[0]
        self.assertIn("image_delete_status = 'failed'", update_fail_sql)

    def test_process_raw_deletion_queue_marks_deleted_and_retryable_failed(self):
        client = Mock()
        client.query.return_value.result.side_effect = [
            [
                {"queue_id": "q1", "raw_run_id": "r1", "source_id": "s1", "s3_prefix": "s3://bucket/menus/s1/r1", "raw_uri": "s3://bucket/menus/s1/r1/response.html", "attempt_count": 0},
                {"queue_id": "q2", "raw_run_id": "r2", "source_id": "s1", "s3_prefix": "s3://bucket/menus/s1/r2", "raw_uri": "s3://bucket/menus/s1/r2/response.html", "attempt_count": 1},
            ],
            [],
            [],
        ]
        with patch("menu_ingestion.retention.delete_s3_uri_all_versions", side_effect=[4, RuntimeError("access denied")]):
            out = retention.process_raw_deletion_queue(client, "crumbs_v2_dev", s3_client=Mock())
        self.assertEqual(out, {"processed": 2, "deleted": 1, "failed": 1, "objects_removed": 4})
        self.assertIn("status = 'deleted'", client.query.call_args_list[1].args[0])
        self.assertIn("status = 'failed'", client.query.call_args_list[2].args[0])


if __name__ == "__main__":
    unittest.main()
