import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import control
import isolate

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


class IsolateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        patcher = patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git(self.repo, "init", "-q")

    def git(self, cwd, *args, check=True):
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if check and result.returncode:
            self.fail(result.stderr.decode("utf-8", "replace"))
        return result

    def commit(self, message="commit"):
        self.git(self.repo, "add", "-A")
        self.git(
            self.repo,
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
            message,
        )
        return self.git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()

    def test_create_detached_worktree_without_changing_original(self):
        (self.repo / "tracked.txt").write_text("base\n")
        base = self.commit()
        (self.repo / "local.txt").write_text("untracked\n")
        index_before = (self.repo / ".git/index").read_bytes()
        branch_before = self.git(self.repo, "symbolic-ref", "HEAD").stdout
        target = self.base / "worktree"

        result = isolate.create(self.repo, target)

        self.assertEqual(result, base)
        self.assertEqual(
            self.git(target, "rev-parse", "HEAD").stdout.decode().strip(), base
        )
        self.assertNotEqual(
            self.git(target, "symbolic-ref", "-q", "HEAD", check=False).returncode, 0
        )
        self.assertEqual((target / "tracked.txt").read_text(), "base\n")
        self.assertFalse((target / "local.txt").exists())
        self.assertEqual((self.repo / "tracked.txt").read_text(), "base\n")
        self.assertEqual((self.repo / "local.txt").read_text(), "untracked\n")
        self.assertEqual(
            self.git(self.repo, "symbolic-ref", "HEAD").stdout, branch_before
        )
        self.assertEqual((self.repo / ".git/index").read_bytes(), index_before)
        self.assertEqual(
            self.git(self.repo, "status", "--porcelain", "--untracked-files=no").stdout,
            b"",
        )

    def test_create_refuses_dirty_tracked_files(self):
        tracked = self.repo / "tracked.txt"
        tracked.write_text("base\n")
        self.commit()
        tracked.write_text("changed\n")

        first = self.base / "first"
        with self.assertRaises(ValueError):
            isolate.create(self.repo, first)
        self.assertFalse(os.path.lexists(str(first)))

        self.git(self.repo, "add", "tracked.txt")
        second = self.base / "second"
        with self.assertRaises(ValueError):
            isolate.create(self.repo, second)
        self.assertFalse(os.path.lexists(str(second)))
        self.assertEqual(tracked.read_text(), "changed\n")

    def test_create_requires_absolute_repository_root_with_head(self):
        unborn = self.base / "unborn"
        with self.assertRaises(ValueError):
            isolate.create(self.repo, unborn)
        self.assertFalse(unborn.exists())

        (self.repo / "tracked.txt").write_text("base\n")
        self.commit()
        subdir = self.repo / "sub"
        subdir.mkdir()
        existing = self.base / "existing"
        existing.mkdir()
        plain = self.base / "plain"
        plain.mkdir()

        invalid = [
            (Path("relative-repo"), self.base / "wt1"),
            (self.repo, Path("relative-wt")),
            (self.repo, existing),
            (subdir, self.base / "wt2"),
            (plain, self.base / "wt3"),
        ]
        for cwd, target in invalid:
            with self.subTest(cwd=cwd, target=target):
                with self.assertRaises(ValueError):
                    isolate.create(cwd, target)

    def test_diff_includes_new_files_and_leaves_indexes_unchanged(self):
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        (self.repo / "keep.txt").write_text("old\n")
        (self.repo / "gone.txt").write_text("bye\n")
        base = self.commit()
        worktree = self.base / "worktree"
        self.assertEqual(isolate.create(self.repo, worktree), base)

        (worktree / "keep.txt").write_text("new\n")
        (worktree / "new.txt").write_text("added\n")
        (worktree / "ignored.txt").write_text("secret\n")
        (worktree / "binary.bin").write_bytes(b"\x00\x01\xffdata")
        (worktree / "gone.txt").unlink()

        index = (
            self.git(worktree, "rev-parse", "--git-path", "index")
            .stdout.decode()
            .strip()
        )
        index_path = Path(index)
        if not index_path.is_absolute():
            index_path = worktree / index_path
        index_before = index_path.read_bytes()
        original_index_before = (self.repo / ".git/index").read_bytes()

        patch_bytes = isolate.diff(worktree, base)

        self.assertIsInstance(patch_bytes, bytes)
        self.assertIn(b"diff --git a/keep.txt b/keep.txt", patch_bytes)
        self.assertIn(b"+new", patch_bytes)
        self.assertIn(b"diff --git a/new.txt b/new.txt", patch_bytes)
        self.assertIn(b"+added", patch_bytes)
        self.assertIn(b"diff --git a/gone.txt b/gone.txt", patch_bytes)
        self.assertIn(b"diff --git a/binary.bin b/binary.bin", patch_bytes)
        self.assertIn(b"GIT binary patch", patch_bytes)
        self.assertNotIn(b"ignored.txt", patch_bytes)
        self.assertNotIn(b"secret", patch_bytes)
        self.assertEqual(index_path.read_bytes(), index_before)
        self.assertEqual((self.repo / ".git/index").read_bytes(), original_index_before)
        self.assertEqual(
            self.git(worktree, "diff", "--cached", "--name-only").stdout, b""
        )

    def test_review_requires_current_digest(self):
        (self.repo / "a").write_text("old")
        self.commit()
        folder = self.base / "job"
        folder.mkdir()
        wt = self.base / "checkout"
        base = isolate.create(self.repo, wt)
        (folder / "meta").write_text(
            json.dumps(dict(worktree=str(wt), base=base, cwd=str(self.repo)))
        )
        (folder / "result").write_text('{"status":"completed"}')
        (wt / "a").write_text("new")
        old = control.review(folder, {})
        (wt / "b").write_text("other")
        with self.assertRaises(ValueError):
            control.review(folder, {"apply_sha256": old["sha256"]})
        self.assertEqual((self.repo / "a").read_text(), "old")
        current = control.review(folder, {})
        control.review(folder, {"apply_sha256": current["sha256"]})
        self.assertEqual((self.repo / "b").read_text(), "other")
        self.assertEqual((self.repo / "a").read_text(), "new")

    def test_diff_clean_worktree_is_empty(self):
        (self.repo / "tracked.txt").write_text("base\n")
        base = self.commit()
        worktree = self.base / "worktree"
        isolate.create(self.repo, worktree)
        self.assertEqual(isolate.diff(worktree, base), b"")


if __name__ == "__main__":
    unittest.main()
