import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import merge

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


class MergeTest(unittest.TestCase):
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

    def make_patch(self, mutate):
        mutate()
        self.git(self.repo, "add", "-A")
        data = self.git(self.repo, "diff", "--cached", "--binary").stdout
        self.git(self.repo, "reset", "--hard", "-q")
        self.git(self.repo, "clean", "-fdq")
        return data

    def test_combine_multiple_patches_without_touching_repo(self):
        (self.repo / "a.txt").write_text("one\n")
        (self.repo / "gone.txt").write_text("bye\n")
        base = self.commit()
        first = self.make_patch(lambda: (self.repo / "a.txt").write_text("two\n"))
        second = self.make_patch(
            lambda: (
                (self.repo / "new.txt").write_text("added\n"),
                (self.repo / "gone.txt").unlink(),
            )
        )
        index_before = (self.repo / ".git/index").read_bytes()

        combined = merge.combine(self.repo, base, [first, second])

        self.assertIsInstance(combined, bytes)
        self.assertIn(b"diff --git a/a.txt b/a.txt", combined)
        self.assertIn(b"+two", combined)
        self.assertIn(b"diff --git a/new.txt b/new.txt", combined)
        self.assertIn(b"+added", combined)
        self.assertIn(b"diff --git a/gone.txt b/gone.txt", combined)
        self.assertEqual((self.repo / "a.txt").read_text(), "one\n")
        self.assertTrue((self.repo / "gone.txt").exists())
        self.assertFalse((self.repo / "new.txt").exists())
        self.assertEqual((self.repo / ".git/index").read_bytes(), index_before)
        self.assertEqual(
            self.git(self.repo, "status", "--porcelain", "--untracked-files=all").stdout,
            b"",
        )

        merge.apply(self.repo, base, combined)
        self.assertEqual((self.repo / "a.txt").read_text(), "two\n")
        self.assertEqual((self.repo / "new.txt").read_text(), "added\n")
        self.assertFalse((self.repo / "gone.txt").exists())
        self.assertEqual(self.git(self.repo, "diff", "--cached", "--name-only").stdout, b"")

    def test_combine_conflict_keeps_real_index_and_worktree(self):
        (self.repo / "shared.txt").write_text("base\n")
        base = self.commit()
        first = self.make_patch(lambda: (self.repo / "shared.txt").write_text("one\n"))
        second = self.make_patch(lambda: (self.repo / "shared.txt").write_text("two\n"))
        index_before = (self.repo / ".git/index").read_bytes()

        with self.assertRaises(RuntimeError):
            merge.combine(self.repo, base, [first, second])

        self.assertEqual((self.repo / "shared.txt").read_text(), "base\n")
        self.assertEqual((self.repo / ".git/index").read_bytes(), index_before)
        self.assertEqual(
            self.git(self.repo, "status", "--porcelain", "--untracked-files=all").stdout,
            b"",
        )

    def test_binary_patches_combine_and_apply(self):
        (self.repo / "bin.dat").write_bytes(b"\x00\x01base\xff")
        base = self.commit()
        first = self.make_patch(
            lambda: (self.repo / "bin.dat").write_bytes(b"\x00\xfechanged\xff")
        )
        second = self.make_patch(
            lambda: (self.repo / "added.bin").write_bytes(b"\x00\x02\xffadded")
        )

        combined = merge.combine(self.repo, base, [first, second])

        self.assertIn(b"GIT binary patch", combined)
        merge.apply(self.repo, base, combined)
        self.assertEqual((self.repo / "bin.dat").read_bytes(), b"\x00\xfechanged\xff")
        self.assertEqual((self.repo / "added.bin").read_bytes(), b"\x00\x02\xffadded")

    def test_apply_rejects_dirty_tracked_tree_and_changed_head(self):
        (self.repo / "a.txt").write_text("base\n")
        base = self.commit()
        patch = self.make_patch(
            lambda: (
                (self.repo / "a.txt").write_text("new\n"),
                (self.repo / "new.txt").write_text("added\n"),
            )
        )

        (self.repo / "a.txt").write_text("local\n")
        with self.assertRaises(ValueError):
            merge.apply(self.repo, base, patch)
        self.assertEqual((self.repo / "a.txt").read_text(), "local\n")
        self.assertFalse((self.repo / "new.txt").exists())

        self.git(self.repo, "add", "a.txt")
        with self.assertRaises(ValueError):
            merge.apply(self.repo, base, patch)
        self.assertEqual((self.repo / "a.txt").read_text(), "local\n")

        self.git(self.repo, "reset", "--hard", "-q")
        self.git(self.repo, "clean", "-fdq")
        (self.repo / "other.txt").write_text("other\n")
        new_base = self.commit()
        with self.assertRaises(ValueError):
            merge.apply(self.repo, base, patch)
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")
        self.assertFalse((self.repo / "new.txt").exists())
        with self.assertRaises(ValueError):
            merge.apply(self.repo, new_base[:12], patch)

    def test_apply_refuses_to_overwrite_untracked_files(self):
        (self.repo / "a.txt").write_text("base\n")
        base = self.commit()
        patch = self.make_patch(
            lambda: (
                (self.repo / "a.txt").write_text("new\n"),
                (self.repo / "new.txt").write_text("theirs\n"),
            )
        )
        (self.repo / "new.txt").write_text("mine\n")

        with self.assertRaises(RuntimeError):
            merge.apply(self.repo, base, patch)
        self.assertEqual((self.repo / "new.txt").read_text(), "mine\n")
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")

        (self.repo / "new.txt").unlink()
        (self.repo / "orphan.txt").write_text("old\n")
        crafted = (
            b"diff --git a/orphan.txt b/orphan.txt\n"
            b"--- a/orphan.txt\n"
            b"+++ b/orphan.txt\n"
            b"@@ -1 +1 @@\n"
            b"-old\n"
            b"+new\n"
        )
        with self.assertRaises(RuntimeError):
            merge.apply(self.repo, base, crafted)
        self.assertEqual((self.repo / "orphan.txt").read_text(), "old\n")
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")

        (self.repo / "orphan.txt").unlink()
        merge.apply(self.repo, base, patch)
        self.assertEqual((self.repo / "a.txt").read_text(), "new\n")
        self.assertEqual((self.repo / "new.txt").read_text(), "theirs\n")

    def test_input_validation(self):
        (self.repo / "a.txt").write_text("base\n")
        base = self.commit()
        patch = self.make_patch(lambda: (self.repo / "a.txt").write_text("new\n"))
        subdir = self.repo / "sub"
        subdir.mkdir()
        plain = self.base / "plain"
        plain.mkdir()

        for cwd in (Path("relative-repo"), subdir, plain):
            with self.subTest(cwd=cwd):
                with self.assertRaises(ValueError):
                    merge.combine(cwd, base, [patch])
        with self.assertRaises(ValueError):
            merge.combine(self.repo, base[:12], [patch])
        for bad in ([], [patch] * 5, [b"x", "text"], b"raw", None):
            with self.subTest(patches=bad):
                with self.assertRaises(ValueError):
                    merge.combine(self.repo, base, bad)
        with self.assertRaises(ValueError):
            merge.apply(self.repo, base, "not-bytes")


if __name__ == "__main__":
    unittest.main()
