import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from policy import route, usage


def write_job(root, name, meta=None, result=None, raw_meta=None, raw_result=None):
    job = Path(root) / name
    job.mkdir()
    if raw_meta is not None:
        (job / "meta").write_text(raw_meta, encoding="utf-8")
    elif meta is not None:
        (job / "meta").write_text(json.dumps(meta), encoding="utf-8")
    if raw_result is not None:
        (job / "result").write_text(raw_result, encoding="utf-8")
    elif result is not None:
        (job / "result").write_text(json.dumps(result), encoding="utf-8")


def local_ts(year, month, day):
    return datetime(year, month, day, 12, 0, 0).timestamp()


class TestRoute(unittest.TestCase):
    def test_explicit_values_win_and_invalid_rejected(self):
        hard = "hard debugging concurrency architecture 架构 并发"
        self.assertEqual(route(hard, "flash"), "flash")
        self.assertEqual(route("fix typo", "pro"), "pro")
        for value in ("Flash", "PRO", "other", "", None, "auto "):
            with self.assertRaises(ValueError):
                route("fix typo", value)

    def test_auto_conservative_keywords(self):
        self.assertEqual(route("fix a typo in the README"), "flash")
        self.assertEqual(route("修复文档错别字"), "flash")
        for task in (
            "hard debugging a subtle bug",
            "root cause analysis for a flaky test",
            "排查死锁和竞态问题",
            "解决多线程并发和线程安全问题",
            "redesign the distributed system architecture",
            "进行分布式架构设计和技术选型",
        ):
            self.assertEqual(route(task), "pro", task)
        self.assertEqual(route("make error handling graceful"), "flash")

    def test_auto_rejects_non_string_task(self):
        with self.assertRaises(TypeError):
            route(None)


class TestUsage(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "jobs"
        self.root.mkdir()
        self.project_a = base / "project-a"
        self.project_b = base / "project-b"
        self.project_a.mkdir()
        self.project_b.mkdir()
        self.cwd_a = os.path.realpath(self.project_a)
        self.cwd_b = os.path.realpath(self.project_b)
        self.day1 = "2026-12-18"
        self.day2 = "2026-12-19"
        self.ts1 = local_ts(2026, 12, 18)
        self.ts2 = local_ts(2026, 12, 19)

    def meta(self, cwd, model, started):
        return {
            "cwd": cwd,
            "model": model,
            "started": started,
            "prompt": "SECRET PROMPT",
        }

    def result(self, status, tokens):
        return {
            "status": status,
            "tokens": tokens,
            "text": "SECRET OUTPUT",
            "error": "SECRET ERROR",
        }

    def add_valid_jobs(self):
        write_job(
            self.root,
            "a",
            self.meta(self.cwd_a, "flash", self.ts1),
            self.result(
                "completed",
                {
                    "input": 10,
                    "output": 4,
                    "cache_read": 2,
                    "text": "SECRET TOKEN TEXT",
                    "flag": True,
                },
            ),
        )
        write_job(
            self.root,
            "b",
            self.meta(self.cwd_a, "flash", self.ts1),
            self.result("failed", {"input": 5, "output": 1, "reasoning": 3}),
        )
        write_job(
            self.root,
            "c",
            self.meta(self.cwd_b, "pro", self.ts1),
            self.result("completed", {"input": 100, "output": 20.5}),
        )
        write_job(
            self.root,
            "d",
            self.meta(self.cwd_a, "pro", self.ts2),
            self.result("completed", {"input": 7, "output": 7}),
        )

    def test_aggregates_and_filters(self):
        self.add_valid_jobs()
        totals = usage(self.root)
        self.assertEqual(set(totals), {"flash", "pro"})
        self.assertEqual(
            totals["flash"],
            {
                "jobs": 2,
                "statuses": {"completed": 1, "failed": 1},
                "tokens": {"input": 15, "output": 5, "cache_read": 2, "reasoning": 3},
            },
        )
        self.assertEqual(
            totals["pro"],
            {
                "jobs": 2,
                "statuses": {"completed": 2},
                "tokens": {"input": 107, "output": 27.5},
            },
        )
        rendered = json.dumps(totals)
        self.assertNotIn("SECRET", rendered)

        day1 = usage(self.root, day=self.day1)
        self.assertEqual(day1["flash"]["jobs"], 2)
        self.assertEqual(day1["pro"]["jobs"], 1)
        self.assertEqual(day1["pro"]["tokens"], {"input": 100, "output": 20.5})

        day2 = usage(self.root, day=self.day2)
        self.assertEqual(day2["flash"], {"jobs": 0, "statuses": {}, "tokens": {}})
        self.assertEqual(day2["pro"]["jobs"], 1)
        self.assertEqual(day2["pro"]["tokens"], {"input": 7, "output": 7})

        cwd_a = usage(self.root, day=self.day1, cwd=self.cwd_a)
        self.assertEqual(cwd_a["flash"]["jobs"], 2)
        self.assertEqual(cwd_a["pro"]["jobs"], 0)

        cwd_b = usage(self.root, day=self.day1, cwd=self.project_b)
        self.assertEqual(cwd_b["flash"]["jobs"], 0)
        self.assertEqual(cwd_b["pro"]["jobs"], 1)
        self.assertEqual(cwd_b["pro"]["tokens"], {"input": 100, "output": 20.5})

    def test_ignores_malformed_and_legacy(self):
        self.add_valid_jobs()
        write_job(
            self.root,
            "legacy",
            result=self.result("completed", {"input": 999}),
        )
        write_job(
            self.root,
            "no-result",
            self.meta(self.cwd_a, "flash", self.ts1),
        )
        write_job(
            self.root,
            "bad-meta-json",
            raw_meta="{bad",
            result=self.result("completed", {"input": 999}),
        )
        write_job(
            self.root,
            "bad-result-json",
            self.meta(self.cwd_a, "flash", self.ts1),
            raw_result="{bad",
        )
        write_job(
            self.root,
            "non-object",
            raw_meta="[]",
            raw_result=json.dumps(self.result("completed", {"input": 999})),
        )
        write_job(
            self.root,
            "bad-model",
            self.meta(self.cwd_a, "auto", self.ts1),
            self.result("completed", {"input": 999}),
        )
        write_job(
            self.root,
            "relative-cwd",
            self.meta("relative/path", "flash", self.ts1),
            self.result("completed", {"input": 999}),
        )
        write_job(
            self.root,
            "bad-started",
            self.meta(self.cwd_a, "flash", "2026-12-18"),
            self.result("completed", {"input": 999}),
        )
        write_job(
            self.root,
            "bool-started",
            self.meta(self.cwd_a, "flash", True),
            self.result("completed", {"input": 999}),
        )
        write_job(
            self.root,
            "bad-status",
            self.meta(self.cwd_a, "flash", self.ts1),
            {"status": "", "tokens": {"input": 999}},
        )
        write_job(
            self.root,
            "bad-tokens",
            self.meta(self.cwd_a, "flash", self.ts1),
            {"status": "completed", "tokens": ["input", 999]},
        )
        write_job(
            self.root,
            "missing-tokens",
            self.meta(self.cwd_a, "flash", self.ts1),
            {"status": "completed"},
        )
        (self.root / "plain-file").write_text("ignored", encoding="utf-8")

        totals = usage(self.root)
        self.assertEqual(totals["flash"]["jobs"], 2)
        self.assertEqual(totals["flash"]["tokens"]["input"], 15)
        self.assertEqual(totals["pro"]["jobs"], 2)

    def test_missing_root_and_invalid_filters(self):
        missing = Path(self.temp.name) / "missing"
        self.assertEqual(
            usage(missing),
            {
                "flash": {"jobs": 0, "statuses": {}, "tokens": {}},
                "pro": {"jobs": 0, "statuses": {}, "tokens": {}},
            },
        )
        for day in ("2026-1-1", "2026-13-01", "not-a-day", 20261218):
            with self.assertRaises(ValueError):
                usage(self.root, day=day)
        with self.assertRaises(ValueError):
            usage(self.root, cwd="relative/path")


if __name__ == "__main__":
    unittest.main()
