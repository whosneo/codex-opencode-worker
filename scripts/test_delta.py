import base64
import hashlib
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


class DeltaTransferTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.parent = self.base / "out"
        self.parent.mkdir()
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

    def tree(self, repo, rev="HEAD"):
        return self.git(repo, "rev-parse", rev + "^{tree}").stdout.decode().strip()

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

    def assert_independent(self, restored, tree, old_commit):
        self.assertEqual(self.tree(restored), tree)
        self.assertEqual(
            self.git(restored, "rev-list", "--parents", "-n", "1", "HEAD")
            .stdout.decode()
            .split(),
            [self.head(restored)],
        )
        self.assertEqual(
            self.git(restored, "status", "--porcelain", "--untracked-files=all")
            .stdout,
            b"",
        )
        objects = self.objects(restored)
        self.assertEqual(
            [sha for sha, kind in objects.items() if kind == "commit"],
            [self.head(restored)],
        )
        self.assertNotIn(old_commit, objects)

    def test_incremental_same_tree(self):
        (self.repo / "keep.txt").write_text("same\n")
        old_commit = self.commit("old")
        tree = self.tree(self.repo)
        full = transfer.snapshot(self.repo)
        self.assertNotIn("previous", full)
        prior = transfer.restore(full, self.parent)
        self.assert_independent(prior, tree, old_commit)

        data = transfer.snapshot(self.repo, tree)
        self.assertEqual(
            set(data), {"base", "tree", "pack", "previous"}
        )
        self.assertEqual(data["previous"], tree)
        self.assertEqual(data["tree"], tree)
        pack = base64.b64decode(data["pack"], validate=True)
        self.assertTrue(pack.startswith(b"PACK"))
        self.assertEqual(len(pack), 32)
        self.assertEqual(json.loads(json.dumps(data)), data)

        out = self.base / "out-same"
        out.mkdir()
        restored = transfer.restore(data, out, prior=prior)
        self.assertEqual(restored.parent, out)
        self.assert_independent(restored, tree, old_commit)
        self.assertEqual((restored / "keep.txt").read_text(), "same\n")
        self.assertEqual(self.tree(prior), tree)

    def test_incremental_modified_tree_without_history(self):
        big = b"".join(
            hashlib.sha256(b"old" + i.to_bytes(2, "big")).digest()
            for i in range(128)
        )
        (self.repo / "keep.txt").write_text("old\n")
        (self.repo / "removed.txt").write_text("removed secret\n")
        (self.repo / "unchanged.bin").write_bytes(big)
        old_commit = self.commit("old")
        old_tree = self.tree(self.repo)
        full = transfer.snapshot(self.repo)
        prior = transfer.restore(full, self.parent)
        self.assert_independent(prior, old_tree, old_commit)

        (self.repo / "keep.txt").write_text("new\n")
        (self.repo / "removed.txt").unlink()
        (self.repo / "nested").mkdir()
        binary = bytes(range(256)) * 3 + b"\x00\xff"
        (self.repo / "nested" / "data.bin").write_bytes(binary)
        new_commit = self.commit("new")
        new_tree = self.tree(self.repo)
        self.assertNotEqual(old_tree, new_tree)

        data = transfer.snapshot(self.repo, old_tree)
        self.assertEqual(data["base"], new_commit)
        self.assertEqual(data["previous"], old_tree)
        self.assertEqual(data["tree"], new_tree)
        pack = base64.b64decode(data["pack"], validate=True)
        self.assertTrue(pack.startswith(b"PACK"))
        self.assertLessEqual(len(pack), transfer.MAX_PACK)

        full_pack = base64.b64decode(
            transfer.snapshot(self.repo)["pack"], validate=True
        )
        self.assertLess(len(pack), len(full_pack))

        restored = transfer.restore(json.dumps(data), self.parent, prior=prior)
        self.assert_independent(restored, new_tree, old_commit)
        self.assertEqual((restored / "keep.txt").read_text(), "new\n")
        self.assertFalse((restored / "removed.txt").exists())
        removed = self.git(prior, "rev-parse", "HEAD:removed.txt").stdout.decode().strip()
        self.assertNotIn(removed, self.objects(restored))
        self.assertEqual((restored / "nested" / "data.bin").read_bytes(), binary)
        self.assertEqual((restored / "unchanged.bin").read_bytes(), big)
        self.assertEqual(self.tree(prior), old_tree)
        self.assertEqual((prior / "keep.txt").read_text(), "old\n")

    def test_snapshot_without_previous_or_missing_tree_is_full(self):
        (self.repo / "a.txt").write_text("a\n")
        old_commit = self.commit()
        tree = self.tree(self.repo)
        blob = (
            self.git(self.repo, "rev-parse", "HEAD:a.txt").stdout.decode().strip()
        )

        full = transfer.snapshot(self.repo)
        self.assertNotIn("previous", full)
        self.assertEqual(full["tree"], tree)
        self.assert_independent(
            transfer.restore(full, self.parent), tree, old_commit
        )

        unknown = "0" * len(tree)
        for previous in (None, unknown, blob, "not-a-sha"):
            with self.subTest(previous=previous):
                data = transfer.snapshot(self.repo, previous)
                self.assertNotIn("previous", data)
                self.assertEqual(data["tree"], tree)
                self.assertTrue(
                    base64.b64decode(data["pack"], validate=True).startswith(b"PACK")
                )

    def test_restore_incremental_requires_matching_prior(self):
        (self.repo / "a.txt").write_text("old\n")
        old_commit = self.commit("old")
        old_tree = self.tree(self.repo)
        prior = transfer.restore(transfer.snapshot(self.repo), self.parent)

        (self.repo / "a.txt").write_text("new\n")
        self.commit("new")
        data = transfer.snapshot(self.repo, old_tree)
        self.assertEqual(data["previous"], old_tree)

        other = self.base / "other"
        other.mkdir()
        self.git(other, "init", "-q")
        (other / "a.txt").write_text("other\n")
        self.git(other, "add", "-A")
        self.git(other, *GIT_ID, "commit", "-q", "-m", "other")
        wrong_parent = self.base / "wrong-parent"
        wrong_parent.mkdir()
        wrong = transfer.restore(transfer.snapshot(other), wrong_parent)

        plain = self.base / "plain"
        plain.mkdir()
        parent = self.base / "fail"
        parent.mkdir()
        cases = [
            (data, None),
            (data, self.base / "missing"),
            (data, plain),
            (data, wrong),
            (dict(data, previous="not-a-sha"), prior),
            (dict(data, previous="0" * len(old_tree)), prior),
        ]
        for item, prior_repo in cases:
            with self.subTest(prior=prior_repo):
                kwargs = {} if prior_repo is None else {"prior": prior_repo}
                with self.assertRaises(ValueError):
                    transfer.restore(item, parent, **kwargs)
                self.assertEqual(list(parent.iterdir()), [])

    def test_local_prior_pack_not_limited_but_remote_pack_is(self):
        big = b"".join(
            hashlib.sha256(i.to_bytes(2, "big")).digest() for i in range(256)
        )
        (self.repo / "big.bin").write_bytes(big)
        old_commit = self.commit("old")
        old_tree = self.tree(self.repo)
        prior = transfer.restore(
            transfer.snapshot(self.repo), self.parent
        )
        self.assert_independent(prior, old_tree, old_commit)
        old_pack = transfer._pack(prior, old_tree, limit=None)
        self.assertGreater(len(old_pack), 512)

        (self.repo / "small.txt").write_text("delta\n")
        self.commit("small delta")
        new_tree = self.tree(self.repo)

        with patch.object(transfer, "MAX_PACK", 512):
            data = transfer.snapshot(self.repo, old_tree)
            self.assertEqual(data["previous"], old_tree)
            self.assertLessEqual(
                len(base64.b64decode(data["pack"], validate=True)), 512
            )
            out = self.base / "delta"
            out.mkdir()
            restored = transfer.restore(data, out, prior=prior)
        self.assert_independent(restored, new_tree, old_commit)
        self.assertEqual((restored / "big.bin").read_bytes(), big)
        self.assertEqual((restored / "small.txt").read_text(), "delta\n")

        (self.repo / "too-big.bin").write_bytes(big[::-1])
        self.commit("too big delta")
        with patch.object(transfer, "MAX_PACK", 512):
            with self.assertRaises(ValueError):
                transfer.snapshot(self.repo, new_tree)


if __name__ == "__main__":
    unittest.main()
