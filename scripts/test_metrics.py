import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import metrics


class MetricsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def record(self, name, data=None, size=10, error=False):
        metrics.record(self.root, name, data, size, error=error)

    def test_counts_by_tool_and_day(self):
        self.record("review", {"diff": "é\n"}, size=120)
        self.record("review", {"diff": "abc"}, size=40, error=True)
        self.record("gather", {"diff": "你好", "files": []}, size=80)
        self.record("delegate", {"diff": "ignored", "content": "secret"}, size=30)
        self.record("jobs", {}, size=5)
        self.record("integrate", {"diff": "ignored"}, size=7, error=True)

        day = metrics.read(self.root)
        self.assertEqual(
            day,
            {
                "review": {
                    "calls": 2,
                    "errors": 1,
                    "response_bytes": 160,
                    "diff_bytes": 6,
                },
                "gather": {
                    "calls": 1,
                    "errors": 0,
                    "response_bytes": 80,
                    "diff_bytes": 6,
                },
                "delegate": {
                    "calls": 1,
                    "errors": 0,
                    "response_bytes": 30,
                    "diff_bytes": 0,
                },
                "jobs": {
                    "calls": 1,
                    "errors": 0,
                    "response_bytes": 5,
                    "diff_bytes": 0,
                },
                "integrate": {
                    "calls": 1,
                    "errors": 1,
                    "response_bytes": 7,
                    "diff_bytes": 0,
                },
            },
        )
        other = date.today() - timedelta(days=1)
        self.assertEqual(metrics.read(self.root, other.isoformat()), {})

    def test_payload_and_secrets_are_never_written(self):
        secret = "task-secret-token-123456"
        data = {
            "task": "private task text",
            "session": "ses_secret",
            "diff": "sensitive diff " + secret,
            "credentials": secret,
        }
        self.record("review", data, size=999)
        self.record("integrate", {"error": secret, "token": secret}, size=1)
        stored = []
        for path in self.root.rglob("*"):
            if path.is_file():
                stored.append(path.read_bytes())
        blob = b"\n".join(stored)
        for value in (
            secret.encode(),
            b"private task text",
            b"ses_secret",
            b"sensitive diff",
        ):
            self.assertNotIn(value, blob)
        self.assertIn(b"review", blob)
        self.assertIn(b"integrate", blob)

    def test_retention_removes_expired_days(self):
        start = date(2026, 1, 1)
        expired = date(2026, 1, 1)
        kept = expired + timedelta(days=metrics.RETENTION_DAYS - 1)
        current = kept + timedelta(days=1)
        with patch.object(metrics, "_today", return_value=expired):
            self.record("review", {"diff": "x"}, size=3)
        with patch.object(metrics, "_today", return_value=kept):
            self.record("gather", {"diff": "y"}, size=4)
            self.assertIn("review", metrics.read(self.root, expired.isoformat()))
            self.assertIn("gather", metrics.read(self.root))
        with patch.object(metrics, "_today", return_value=current):
            self.record("result", {}, size=2)
            self.assertEqual(metrics.read(self.root, expired.isoformat()), {})
            self.assertEqual(metrics.read(self.root, kept.isoformat())["gather"]["calls"], 1)
            self.assertEqual(metrics.read(self.root)["result"]["calls"], 1)
        folder = self.root / "metrics"
        self.assertFalse((folder / (expired.isoformat() + ".json")).exists())
        self.assertTrue((folder / (kept.isoformat() + ".json")).is_file())

    def test_concurrent_records_are_serialized(self):
        total = 160
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: self.record("collect", {"rows": []}, size=11), range(total)))
        entry = metrics.read(self.root)["collect"]
        self.assertEqual(
            entry,
            {
                "calls": total,
                "errors": 0,
                "response_bytes": total * 11,
                "diff_bytes": 0,
            },
        )
        leftovers = [p.name for p in (self.root / "metrics").iterdir() if p.name.startswith(".tmp-")]
        self.assertEqual(leftovers, [])

    def test_invalid_inputs_and_failures_do_not_raise(self):
        self.record("unknown", {"task": "secret"}, size=10)
        self.record("review", {"diff": "x"}, size=-1)
        self.record("review", {"diff": "x"}, size=True)
        self.record("review", {"diff": "x"}, size="10")
        metrics.record(self.root, None, {}, 1)
        metrics.record(None, "review", {}, 1)
        self.assertEqual(metrics.read(self.root), {})

        blocker = self.root / "not-a-directory"
        blocker.write_text("x")
        self.assertIsNone(metrics.record(blocker, "review", {}, 1))
        self.assertEqual(metrics.read(blocker), {})

        for bad in ("2026-1-1", "20260101", "2026-02-30", "", 123, None):
            if bad is None:
                continue
            with self.subTest(day=bad):
                with self.assertRaises(ValueError):
                    metrics.read(self.root, bad)

    def test_corrupt_and_partial_files_are_ignored(self):
        folder = self.root / "metrics"
        folder.mkdir()
        today = date.today().isoformat()
        target = folder / (today + ".json")
        target.write_text("{broken")
        self.assertEqual(metrics.read(self.root), {})
        target.write_text(json.dumps({
            "review": {"calls": 2, "errors": -1, "response_bytes": 9, "diff_bytes": "x"},
            "secret": {"calls": 99},
            "gather": "bad",
        }))
        self.assertEqual(
            metrics.read(self.root),
            {
                "review": {
                    "calls": 2,
                    "errors": 0,
                    "response_bytes": 9,
                    "diff_bytes": 0,
                }
            },
        )


if __name__ == "__main__":
    unittest.main()
