import json
import os
import tempfile
import time
import unittest
import uuid
from datetime import datetime
from pathlib import Path

import job_list


class JobListTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "jobs"
        self.root.mkdir()
        self.proj = self.base / "project"
        self.proj.mkdir()
        self.worktree = self.base / "worktree"
        self.worktree.mkdir()

    def add_job(
        self,
        *,
        started=None,
        status="completed",
        cwd=None,
        model="flash",
        meta=None,
        result=None,
        result_exists=True,
        worktree=False,
        folder_mtime=None,
        result_mtime=None,
        folder=None,
    ):
        job = self.root / (folder or uuid.uuid4().hex)
        job.mkdir()
        if started is None:
            started = time.time()
        record = {
            "cwd": str(cwd or self.proj),
            "model": model,
            "started": started,
        }
        if worktree:
            record["worktree"] = str(self.worktree)
            record["base"] = "a" * 40
        if meta:
            record.update(meta)
        (job / "meta").write_text(json.dumps(record), encoding="utf-8")
        if result_exists:
            report = {"status": status}
            if status == "completed":
                report["tokens"] = {
                    "input": 10,
                    "output": 5,
                    "reasoning": 1,
                    "cache_read": 2,
                    "cache_write": 3,
                }
            if result:
                report.update(result)
            (job / "result").write_text(json.dumps(report), encoding="utf-8")
            if result_mtime is not None:
                os.utime(job / "result", (result_mtime, result_mtime))
        if folder_mtime is not None:
            os.utime(job, (folder_mtime, folder_mtime))
        return job

    def test_empty_and_validation(self):
        self.assertEqual(
            job_list.query(self.base / "missing"),
            {
                "jobs": [],
                "total": 0,
                "totals": {
                    "jobs": 0,
                    "duration_ms": 0,
                    "repairs": 0,
                    "failures": 0,
                    "tokens": {},
                },
            },
        )
        for args in (
            "bad",
            {"unknown": 1},
            {"cwd": "relative"},
            {"day": "2026-13-01"},
            {"day": "bad"},
            {"status": ""},
            {"status": 1},
            {"pending": 1},
            {"archive_failed": "yes"},
            {"limit": 0},
            {"limit": 101},
            {"limit": True},
            {"offset": -1},
            {"offset": "1"},
            {"_project_ids": "id"},
            {"_project_ids": [1]},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                job_list.query(self.root, args)

    def test_skips_invalid_folders_and_fields(self):
        self.add_job(status="completed")
        (self.root / "not-a-job").mkdir()
        (self.root / ("a" * 32)).write_text("file")
        bad_meta = self.root / ("b" * 32)
        bad_meta.mkdir()
        (bad_meta / "meta").write_text("{bad")
        bad_result = self.root / ("c" * 32)
        bad_result.mkdir()
        (bad_result / "meta").write_text(
            json.dumps({"cwd": str(self.proj), "model": "flash", "started": time.time()})
        )
        (bad_result / "result").write_text("[]")
        no_status = self.root / ("d" * 32)
        no_status.mkdir()
        (no_status / "meta").write_text(
            json.dumps({"cwd": str(self.proj), "model": "flash", "started": time.time()})
        )
        (no_status / "result").write_text("{}")
        bad_meta_fields = self.root / ("e" * 32)
        bad_meta_fields.mkdir()
        (bad_meta_fields / "meta").write_text(
            json.dumps({"cwd": "relative", "model": "flash", "started": 1})
        )
        (bad_meta_fields / "result").write_text('{"status": "completed"}')
        symlink = self.root / ("f" * 32)
        symlink.symlink_to(no_status, target_is_directory=True)
        got = job_list.query(self.root)
        self.assertEqual(len(got["jobs"]), 1)
        self.assertEqual(got["total"], 1)

    def test_filters_sort_paging_and_internal_ids(self):
        older = self.add_job(started=1000.0, cwd=self.proj)
        newer = self.add_job(started=2000.0, cwd=self.proj, model="pro")
        other = self.add_job(started=1500.0, cwd=self.base)
        got = job_list.query(self.root, {"cwd": str(self.proj)})
        self.assertEqual([j["id"] for j in got["jobs"]], [newer.name, older.name])
        self.assertEqual(got["total"], 2)
        self.assertNotIn(other.name, [j["id"] for j in got["jobs"]])
        page = job_list.query(self.root, {"limit": 1, "offset": 1, "_project_ids": [older.name, newer.name]})
        self.assertEqual([j["id"] for j in page["jobs"]], [older.name])
        self.assertEqual(page["total"], 2)
        self.assertNotIn("next", page)
        first = job_list.query(
            self.root, {"limit": 1, "_project_ids": [older.name, newer.name]}
        )
        self.assertEqual(first["jobs"][0]["id"], newer.name)
        self.assertEqual(first["next"], 1)
        self.assertEqual(first["total"], 2)
        # _project_ids replaces cwd rather than intersecting with another project.
        replaced = job_list.query(
            self.root,
            {"cwd": str(self.base), "limit": 10, "_project_ids": [newer.name]},
        )
        self.assertEqual([j["id"] for j in replaced["jobs"]], [newer.name])
        empty_ids = job_list.query(self.root, {"_project_ids": []})
        self.assertEqual(empty_ids["total"], 0)
        self.assertEqual(empty_ids["jobs"], [])

        day = datetime.fromtimestamp(1500.0).strftime("%Y-%m-%d")
        got_day = job_list.query(self.root, {"day": day})
        self.assertTrue(got_day["jobs"])
        self.assertTrue(
            all(
                datetime.fromtimestamp(j["started"]).strftime("%Y-%m-%d") == day
                for j in got_day["jobs"]
            )
        )
        by_status = job_list.query(self.root, {"status": "probe"})
        self.assertEqual(by_status["total"], 0)

    def test_invalid_path_does_not_hide_other_jobs(self):
        valid = self.add_job()
        invalid = self.add_job(meta={"worktree": "/bad\0path"})
        self.add_job(meta={"cwd": "/broken\0path"})
        rows = {r["id"]: r for r in job_list.query(self.root, {"cwd": str(self.proj)})["jobs"]}
        self.assertIn(valid.name, rows)
        self.assertFalse(rows[invalid.name]["worktree_retained"])

    def test_interrupted_worktree_and_special_jobs(self):
        old = self.add_job(result_exists=False, worktree=True, folder_mtime=time.time()-3600)
        review = self.add_job(worktree=True, status="failed", meta={"peer_review": True})
        integration = self.add_job(worktree=True, status="failed", meta={"integration": {}})
        rows = {x["id"]: x for x in job_list.query(self.root)["jobs"]}
        self.assertEqual(rows[old.name]["recover"], "resume")
        self.assertIsNone(rows[integration.name]["recover"])
        self.assertIsNone(rows[review.name]["recover"])
        self.assertFalse(rows[review.name]["pending"])

    def test_running_and_interrupted_without_result(self):
        now = time.time()
        running = self.add_job(started=now - 5, result_exists=False)
        old = now - 5000
        interrupted = self.add_job(
            started=old, result_exists=False, folder_mtime=now - 2000
        )
        got = job_list.query(self.root)
        out = {j["id"]: j for j in got["jobs"]}
        self.assertEqual(out[running.name]["status"], "running")
        self.assertEqual(out[interrupted.name]["status"], "interrupted")
        self.assertEqual(out[running.name]["tokens"], None)
        self.assertEqual(out[interrupted.name]["recover"], "retry")
        self.assertEqual(
            [j["id"] for j in got["jobs"]], [running.name, interrupted.name]
        )
        self.assertEqual(
            {j["id"] for j in job_list.query(self.root, {"status": "running"})["jobs"]},
            {running.name},
        )

    def test_pending_worktree_resume_archive_and_verification(self):
        finished = self.add_job(
            started=time.time() - 10,
            worktree=True,
            status="failed",
            result={
                "duration_ms": 1234,
                "repairs": 2,
                "tokens": {"input": 7, "output": 3, "flag": True},
                "verification": {
                    "status": "failed",
                    "exit": 2,
                    "duration_ms": 9,
                    "error": "SECRET",
                    "output": "PRIVATE",
                },
                "archive": {"status": "error", "error": "SECRET"},
                "session": "ses_secret",
                "text": "SECRET TASK",
                "error": "SECRET ERROR",
            },
        )
        got = job_list.query(self.root)["jobs"][0]
        self.assertTrue(got["worktree_retained"])
        self.assertTrue(got["pending"])
        self.assertTrue(got["archive_failed"])
        self.assertFalse(got["verified"])
        self.assertEqual(
            got["verification"],
            {"status": "failed", "exit": 2, "duration_ms": 9},
        )
        self.assertEqual(got["recover"], "resume")
        self.assertEqual(got["duration_ms"], 1234)
        self.assertEqual(got["repairs"], 2)
        self.assertEqual(got["tokens"], {"input": 7, "output": 3})
        text = json.dumps(got)
        for secret in (
            "SECRET", "PRIVATE", "ses_secret", '"archive"', '"session"',
            '"text"', '"error"',
        ):
            self.assertNotIn(secret, text)
        self.assertEqual(
            len(job_list.query(self.root, {"pending": True})["jobs"]), 1
        )
        self.assertEqual(
            job_list.query(self.root, {"pending": False})["total"], 0
        )
        self.assertEqual(
            len(job_list.query(self.root, {"archive_failed": True})["jobs"]), 1
        )

        passed = self.add_job(
            worktree=True,
            status="completed",
            result={"verification": {"status": "passed", "exit": 0}},
        )
        got_passed = job_list.query(
            self.root, {"_project_ids": [passed.name]}
        )["jobs"][0]
        self.assertTrue(got_passed["verified"])
        self.assertTrue(got_passed["pending"])
        self.assertIsNone(got_passed["recover"])
        self.assertFalse(got_passed["archive_failed"])

        nonisolated = self.add_job(
            status="failed", result={"verification": {"status": "skipped"}}
        )
        got_plain = job_list.query(
            self.root, {"_project_ids": [nonisolated.name]}
        )["jobs"][0]
        self.assertFalse(got_plain["worktree_retained"])
        self.assertFalse(got_plain["pending"])
        self.assertEqual(got_plain["recover"], "retry")

    def test_removed_worktree_and_successor_marker(self):
        gone = self.add_job(
            worktree=True,
            status="failed",
            meta={"worktree": str(self.base / "gone")},
        )
        got_gone = job_list.query(self.root, {"_project_ids": [gone.name]})["jobs"][0]
        self.assertFalse(got_gone["worktree_retained"])
        self.assertFalse(got_gone["pending"])
        self.assertIsNone(got_gone["recover"])
        self.assertTrue(
            os.path.isabs(json.loads((gone / "meta").read_text())["cwd"])
        )

        successor_id = uuid.uuid4().hex
        resumed = self.add_job(worktree=True, status="completed")
        (resumed / "successor").write_text(successor_id, encoding="utf-8")
        got_resumed = job_list.query(
            self.root, {"_project_ids": [resumed.name]}
        )["jobs"][0]
        self.assertTrue(got_resumed["resumed"])
        self.assertEqual(got_resumed["successor"], successor_id)
        self.assertFalse(got_resumed["archive_failed"])
        self.assertFalse(got_resumed["pending"])

    def test_totals_avoid_retry_chain_double_counting(self):
        base = 1000.0
        for index, failures in enumerate((0, 1, 2)):
            self.add_job(
                started=base + index,
                status="failed" if index < 2 else "completed",
                meta={"failures": failures},
                result={
                    "duration_ms": 100 * (index + 1),
                    "repairs": index,
                    "tokens": {"input": 2, "output": 1},
                },
            )
        got = job_list.query(self.root, {"limit": 1})
        self.assertEqual(len(got["jobs"]), 1)
        self.assertEqual(got["total"], 3)
        self.assertEqual(got["next"], 1)
        self.assertEqual(
            got["totals"],
            {
                "jobs": 3,
                "duration_ms": 600,
                "repairs": 3,
                "failures": 2,
                "tokens": {"input": 6, "output": 3},
            },
        )
        failed = job_list.query(self.root, {"status": "failed"})
        self.assertEqual(failed["totals"]["jobs"], 2)
        self.assertEqual(failed["totals"]["failures"], 1)

    def test_events_are_not_read(self):
        job = self.add_job(status="completed")
        (job / "events").write_text("SECRET EVENT", encoding="utf-8")
        (job / "events").chmod(0)
        self.addCleanup((job / "events").chmod, 0o600)
        got = job_list.query(self.root)
        self.assertEqual(got["total"], 1)
        self.assertNotIn("SECRET EVENT", json.dumps(got))


if __name__ == "__main__":
    unittest.main()
