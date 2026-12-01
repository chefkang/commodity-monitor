from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from publish_foshan_reference import merge_records, dispatch_pending


class PublicReferenceMergeTests(unittest.TestCase):
    def test_preserves_remote_history_and_new_local_date(self):
        remote = [{"date": "2026-11-30", "price": 23270, "observed_at": "2026-12-01T10:00:00+08:00"}]
        local = [{"date": "2026-12-01", "price": 23230, "observed_at": "2026-12-01T17:00:00+08:00"}]
        self.assertEqual([row["date"] for row in merge_records(local, remote)], ["2026-11-30", "2026-12-01"])

    def test_old_local_verification_cannot_overwrite_new_remote_correction(self):
        remote = [{"date": "2026-12-01", "price": 23230, "observed_at": "2026-12-01T17:00:00+08:00"}]
        local = [{"date": "2026-12-01", "price": 23000, "observed_at": "2026-12-01T10:00:00+08:00"}]
        self.assertEqual(merge_records(local, remote), remote)

    def test_later_verification_can_correct_same_date(self):
        remote = [{"date": "2026-12-01", "price": 23000, "observed_at": "2026-12-01T10:00:00+08:00"}]
        local = [{"date": "2026-12-01", "price": 23230, "observed_at": "2026-12-01T17:00:00+08:00"}]
        self.assertEqual(merge_records(local, remote), local)

    def test_unchanged_quote_does_not_publish_only_a_new_check_timestamp(self):
        remote = [{"date": "2026-12-01", "price": 23230, "observed_at": "2026-12-01T10:00:00+08:00"}]
        local = [{"date": "2026-12-01", "price": 23230, "observed_at": "2026-12-01T17:00:00+08:00"}]
        self.assertEqual(merge_records(local, remote), remote)

    def test_failed_dispatch_retains_pending_marker_for_unchanged_csv_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "pending.json"
            marker.write_text('{"commit":"synthetic"}', encoding="utf-8")
            with patch("publish_foshan_reference.run", side_effect=RuntimeError("network failure")):
                with self.assertRaises(RuntimeError):
                    dispatch_pending(Path(directory), marker)
            self.assertTrue(marker.exists())
            with patch("publish_foshan_reference.run", return_value="accepted") as run:
                self.assertTrue(dispatch_pending(Path(directory), marker))
                self.assertIn("daily-pages.yml", run.call_args.args[0])
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
