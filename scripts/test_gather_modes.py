import base64
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import merge
import sync_jobs as sync


GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


class GatherModesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.receipts = self.base / "receipts"
        self.receipts.mkdir()
        patcher = patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "-q")

    def git(self, *args):
        result = subprocess.run(
            ["git", *args],
            cwd=str(self.repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode:
            self.fail(result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def commit(self):
        self.git("add", "-A")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-q",
            "-m",
            "base",
        )
        return self.git("rev-parse", "HEAD").decode().strip()

    def make_patch(self, mutate):
        mutate()
        self.git("add", "-A")
        data = self.git("diff", "--cached", "--binary", "--no-ext-diff", "--no-color")
        self.git("reset", "--hard", "-q")
        self.git("clean", "-fdq")
        return data

    def setup_repo(self):
        (self.repo / "a.txt").write_text("base\n")
        (self.repo / "bin.dat").write_bytes(b"\x00base\xff")
        base = self.commit()
        first = self.make_patch(lambda: (self.repo / "a.txt").write_text("one\n"))
        second = self.make_patch(
            lambda: (self.repo / "bin.dat").write_bytes(b"\x00changed\xff")
        )
        return base, first, second

    def write_receipts(self, base, jobs):
        for job, host in jobs.items():
            (self.receipts / job).write_text(
                json.dumps(dict(host=host, cwd=str(self.repo.resolve()), base=base))
            )

    def forward(self, patches, calls):
        def send(host, name, args):
            self.assertEqual(name, "_export")
            calls.append((host, args["id"]))
            data = patches[args["id"]]
            if isinstance(data, Exception):
                raise data
            return base64.b64encode(data).decode()

        return send

    def test_modes_cache_filter_hunks_and_full_patch(self):
        base, first, second = self.setup_repo()
        jobs = {"1" * 32: "one", "2" * 32: "two"}
        ids = list(jobs)
        self.write_receipts(base, jobs)
        patches = {ids[0]: first, ids[1]: second}
        calls = []
        with patch.object(sync, "RECEIPTS", self.receipts), patch.object(
            sync.remote, "forward", side_effect=self.forward(patches, calls)
        ):
            summary = sync.gather({"ids": ids, "mode": "summary"})
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(summary["paths"]), 2)
            self.assertEqual(set(summary["verified"]), set(ids))
            self.assertEqual(summary["file_count"], 2)
            self.assertEqual(summary["binary_files"], 1)
            self.assertEqual(summary["cwd"], str(self.repo.resolve()))
            self.assertRegex(summary["cache_sha256"], r"^[0-9a-f]{64}$")
            self.assertIn({"path": "bin.dat", "kind": "binary"}, summary["risks"])
            token = summary["cache_sha256"]

            filtered = sync.gather(
                {
                    "ids": ids,
                    "mode": "summary",
                    "files": ["a.txt"],
                    "cache_sha256": token,
                }
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(
                (filtered["file_count"], filtered["binary_files"]), (1, 0)
            )
            self.assertEqual(filtered["sha256"], summary["sha256"])
            self.assertEqual(filtered["cache_sha256"], token)

            files = sync.gather(
                {"ids": ids, "mode": "files", "cache_sha256": token}
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual([item["path"] for item in files["files"]], ["a.txt", "bin.dat"])
            self.assertEqual([item["binary"] for item in files["files"]], [False, True])
            self.assertIn({"path": "bin.dat", "kind": "binary"}, files["risks"])
            only = sync.gather(
                {
                    "ids": ids,
                    "mode": "files",
                    "files": ["bin.dat"],
                    "cache_sha256": token,
                }
            )
            self.assertEqual([item["path"] for item in only["files"]], ["bin.dat"])

            diff = sync.gather(
                {
                    "ids": ids,
                    "mode": "diff",
                    "files": ["a.txt"],
                    "cache_sha256": token,
                }
            )
            self.assertIn("one", diff["diff"])
            self.assertNotIn("bin.dat", diff["diff"])
            self.assertNotIn("next", diff)
            hunk = sync.gather(
                {
                    "ids": ids,
                    "mode": "diff",
                    "files": ["a.txt"],
                    "hunks": [{"path": "a.txt", "index": 0}],
                    "cache_sha256": token,
                }
            )
            self.assertIn("one", hunk["diff"])
            full = sync.full_patch(
                {"ids": ids, "files": ["a.txt"], "cache_sha256": token}
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(full), summary["bytes"])
            self.assertIn(b"diff --git a/a.txt", full)
            self.assertIn(b"diff --git a/bin.dat", full)

    def test_pages_reuse_cache_without_remote_fetch(self):
        (self.repo / "big.txt").write_text("a\n")
        base = self.commit()
        patch_bytes = self.make_patch(
            lambda: (self.repo / "big.txt").write_text("字" * 2000 + "\n")
        )
        job = "3" * 32
        self.write_receipts(base, {job: "one"})
        patches = {job: patch_bytes}
        calls = []
        with patch.object(sync, "RECEIPTS", self.receipts), patch.object(
            sync.remote, "forward", side_effect=self.forward(patches, calls)
        ):
            page = sync.gather({"ids": [job]})
            self.assertEqual(len(calls), 1)
            self.assertIn("next", page)
            self.assertLess(len(page["diff"].encode()), page["bytes"])
            tail = sync.gather(
                {
                    "ids": [job],
                    "offset": page["next"],
                    "cache_sha256": page["cache_sha256"],
                }
            )
            self.assertEqual(len(calls), 1)
            self.assertNotIn("next", tail)
            self.assertEqual(page["diff"] + tail["diff"], sync.full_patch(
                {"ids": [job], "cache_sha256": page["cache_sha256"]}
            ).decode())

    def test_apply_always_refetches_checks_digest_and_baseline(self):
        base, first, second = self.setup_repo()
        job = "4" * 32
        jobs = {job: "one"}
        self.write_receipts(base, jobs)
        patches = {job: first}
        calls = []
        with patch.object(sync, "RECEIPTS", self.receipts), patch.object(
            sync.remote, "forward", side_effect=self.forward(patches, calls)
        ):
            summary = sync.gather({"ids": [job], "mode": "summary"})
            sha, token = summary["sha256"], summary["cache_sha256"]
            self.assertEqual(len(calls), 1)

            (self.repo / "a.txt").write_text("local\n")
            with self.assertRaisesRegex(ValueError, "uncommitted|Tracked|dirty"):
                sync.gather(
                    {
                        "ids": [job],
                        "mode": "apply",
                        "apply_sha256": sha,
                        "cache_sha256": token,
                    }
                )
            self.assertEqual((self.repo / "a.txt").read_text(), "local\n")
            self.assertEqual((self.repo / "bin.dat").read_bytes(), b"\x00base\xff")
            self.assertEqual(len(calls), 2)
            self.git("reset", "--hard", "-q")
            self.git("clean", "-fdq")

            patches[job] = second
            with self.assertRaisesRegex(ValueError, "Empty or changed patch"):
                sync.gather(
                    {
                        "ids": [job],
                        "mode": "apply",
                        "apply_sha256": sha,
                        "cache_sha256": token,
                    }
                )
            self.assertEqual(len(calls), 3)
            self.assertEqual((self.repo / "a.txt").read_text(), "base\n")

            patches[job] = first
            result = sync.gather(
                {
                    "ids": [job],
                    "mode": "apply",
                    "apply_sha256": sha,
                    "cache_sha256": token,
                }
            )
            self.assertEqual(len(calls), 4)
            self.assertTrue(result["applied"])
            self.assertEqual(result["sha256"], sha)
            self.assertEqual((self.repo / "a.txt").read_text(), "one\n")

            self.git("reset", "--hard", "-q")
            self.git("clean", "-fdq")
            legacy = sync.gather({"ids": [job], "apply_sha256": sha})
            self.assertTrue(legacy["applied"])
            self.assertEqual(len(calls), 5)
            self.assertEqual((self.repo / "a.txt").read_text(), "one\n")

    def test_mode_and_cache_validation(self):
        base, first, _ = self.setup_repo()
        job = "5" * 32
        self.write_receipts(base, {job: "one"})
        calls = []
        with patch.object(sync, "RECEIPTS", self.receipts), patch.object(
            sync.remote, "forward", side_effect=self.forward({job: first}, calls)
        ):
            with self.assertRaises(ValueError):
                sync.gather({"ids": [job], "mode": "bad"})
            with self.assertRaises(ValueError):
                sync.gather({"ids": [job], "mode": "apply"})
            with self.assertRaises(ValueError):
                sync.gather({"ids": [job], "mode": "summary", "apply_sha256": "0" * 64})
            with self.assertRaises(ValueError):
                sync.gather({"ids": [job], "mode": "apply", "apply_sha256": "0" * 64, "files": ["a.txt"]})
            with self.assertRaises(ValueError):
                sync.gather({"ids": [job], "mode": "files", "files": "a.txt"})
            with self.assertRaises(ValueError):
                sync.gather({"ids": [job], "mode": "files", "offset": 0})
            with self.assertRaises(ValueError):
                sync.gather({"ids": [job], "cache_sha256": "bad"})
            with self.assertRaises(ValueError):
                sync.gather(
                    {"ids": [job], "hunks": [{"path": "a.txt", "index": 0}], "mode": "summary"}
                )

            summary = sync.gather({"ids": [job], "mode": "summary"})
            token = summary["cache_sha256"]
            with self.assertRaises(ValueError):
                sync.gather(
                    {
                        "ids": [job],
                        "mode": "summary",
                        "cache_sha256": "0" * 64,
                    }
                )
            (self.receipts / ".gather-cache" / token).unlink()
            with self.assertRaisesRegex(ValueError, "expired or unavailable"):
                sync.gather(
                    {"ids": [job], "mode": "summary", "cache_sha256": token}
                )


if __name__ == "__main__":
    unittest.main()
