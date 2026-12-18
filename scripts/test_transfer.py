import base64
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import transfer

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}
GIT_ID = [
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
]


class TransferTest(unittest.TestCase):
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

    def git(self, cwd, *args, input=None, check=True):
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            input=input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if check and result.returncode:
            self.fail(result.stderr.decode("utf-8", "replace"))
        return result

    def commit(self, message="commit"):
        self.git(self.repo, "add", "-A")
        self.git(self.repo, *GIT_ID, "commit", "-q", "-m", message)
        return self.head(self.repo)

    def head(self, repo):
        return self.git(repo, "rev-parse", "HEAD").stdout.decode().strip()

    def objects(self, repo):
        output = self.git(
            repo,
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname) %(objecttype)",
        ).stdout
        return {
            sha.decode(): kind.decode()
            for sha, kind in (line.split() for line in output.splitlines())
        }

    def test_round_trip_preserves_current_tree_only(self):
        (self.repo / ".gitignore").write_text("ignored.log\n")
        (self.repo / "secret.txt").write_text("old secret\n")
        (self.repo / "keep.txt").write_text("old\n")
        old_commit = self.commit("old")
        old_tree = (
            self.git(self.repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
        )
        old_blob = (
            self.git(self.repo, "rev-parse", "HEAD:secret.txt").stdout.decode().strip()
        )

        (self.repo / "secret.txt").unlink()
        (self.repo / "keep.txt").write_text("new\n")
        (self.repo / "nested").mkdir()
        binary = bytes(range(256)) * 17 + b"\x00\xffend"
        (self.repo / "nested" / "data.bin").write_bytes(binary)
        script = self.repo / "run.sh"
        script.write_text("#!/bin/sh\necho ok\n")
        script.chmod(0o755)
        base = self.commit("new")
        tree = self.git(self.repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()

        (self.repo / "untracked.txt").write_text("do not leak\n")
        (self.repo / "ignored.log").write_text("ignored secret\n")
        index_before = (self.repo / ".git" / "index").read_bytes()

        data = transfer.snapshot(self.repo)

        self.assertEqual(set(data), {"base", "tree", "pack"})
        self.assertEqual(data["base"], base)
        self.assertEqual(data["tree"], tree)
        pack = base64.b64decode(data["pack"], validate=True)
        self.assertTrue(pack.startswith(b"PACK"))
        self.assertLessEqual(len(pack), transfer.MAX_PACK)
        self.assertEqual(
            json.loads(json.dumps(data)),
            data,
        )

        restored = transfer.restore(json.dumps(data), self.base)

        self.assertIsInstance(restored, Path)
        self.assertEqual(restored.parent, self.base)
        self.assertTrue((restored / ".git").is_dir())
        self.assertNotEqual(self.head(restored), base)
        self.assertEqual(
            self.git(restored, "rev-parse", "HEAD^{tree}").stdout.decode().strip(),
            tree,
        )
        self.assertEqual(
            self.git(restored, "rev-list", "--parents", "-n", "1", "HEAD")
            .stdout.decode()
            .split(),
            [self.head(restored)],
        )
        self.assertEqual(
            self.git(restored, "status", "--porcelain", "--untracked-files=all").stdout,
            b"",
        )
        self.assertEqual((restored / "keep.txt").read_text(), "new\n")
        self.assertEqual((restored / "nested" / "data.bin").read_bytes(), binary)
        self.assertTrue(os.access(str(restored / "run.sh"), os.X_OK))
        self.assertFalse((restored / "secret.txt").exists())
        self.assertFalse((restored / "untracked.txt").exists())
        self.assertFalse((restored / "ignored.log").exists())

        objects = self.objects(restored)
        self.assertEqual(
            [sha for sha, kind in objects.items() if kind == "commit"],
            [self.head(restored)],
        )
        for old in (old_commit, old_tree, old_blob):
            self.assertNotIn(old, objects)

        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index_before)
        self.assertEqual((self.repo / "untracked.txt").read_text(), "do not leak\n")

    def test_snapshot_requires_clean_absolute_git_root(self):
        tracked = self.repo / "tracked.txt"
        tracked.write_text("base\n")
        self.commit()

        tracked.write_text("changed\n")
        with self.assertRaises(ValueError):
            transfer.snapshot(self.repo)
        self.git(self.repo, "add", "tracked.txt")
        with self.assertRaises(ValueError):
            transfer.snapshot(self.repo)
        self.git(self.repo, "reset", "-q", "--hard", "HEAD")

        subdir = self.repo / "sub"
        subdir.mkdir()
        plain = self.base / "plain"
        plain.mkdir()
        unborn = self.base / "unborn"
        unborn.mkdir()
        self.git(unborn, "init", "-q")
        invalid = [
            Path("relative-repo"),
            subdir,
            plain,
            unborn,
        ]
        for cwd in invalid:
            with self.subTest(cwd=cwd):
                with self.assertRaises(ValueError):
                    transfer.snapshot(cwd)

    def test_snapshot_rejects_submodule_entries(self):
        (self.repo / "a.txt").write_text("a\n")
        base = self.commit()
        self.git(
            self.repo,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            base,
            "sub",
        )
        self.git(self.repo, *GIT_ID, "commit", "-q", "-m", "gitlink")
        with self.assertRaises(ValueError):
            transfer.snapshot(self.repo)

    def test_pack_limit_and_failed_restore_cleanup(self):
        (self.repo / "data.bin").write_bytes(os.urandom(8192))
        self.commit()
        with patch.object(transfer, "MAX_PACK", 128):
            with self.assertRaises(ValueError):
                transfer.snapshot(self.repo)

        data = transfer.snapshot(self.repo)
        parent = self.base / "out"
        parent.mkdir()
        with patch.object(transfer, "MAX_PACK", 128):
            with self.assertRaises(ValueError):
                transfer.restore(data, parent)
        self.assertEqual(list(parent.iterdir()), [])

    def test_restore_rejects_corrupt_snapshot_without_leftovers(self):
        (self.repo / "a.txt").write_text("a\n")
        self.commit()
        data = transfer.snapshot(self.repo)
        parent = self.base / "out"
        parent.mkdir()
        corrupt = b"PACKjunk"
        invalid = [
            "not json",
            {},
            dict(data, base="not-a-sha"),
            dict(data, pack="!!!"),
            dict(data, pack=base64.b64encode(corrupt).decode()),
            dict(data, tree="0" * 40),
        ]
        for item in invalid:
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    transfer.restore(item, parent)
                self.assertEqual(list(parent.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
