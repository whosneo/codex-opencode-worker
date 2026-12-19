import base64
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import isolate
import peer
import sync_jobs as sync

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


class SubmitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.receipts = self.base / "receipts"
        self.receipts.mkdir()
        self.addCleanup(patch.stopall)
        patch.object(sync, "RECEIPTS", self.receipts).start()
        self.ids = ["a" * 32, "b" * 32]
        self.cwd = str(self.base / "project")
        self.base_sha = "1" * 40
        self.snapshot = {"base": self.base_sha, "tree": "2" * 40, "pack": "cGFjaw=="}

    def receipt(self, job, host, cwd=None, base=None):
        (self.receipts / job).write_text(
            json.dumps(
                {
                    "host": host,
                    "cwd": self.cwd if cwd is None else cwd,
                    "base": self.base_sha if base is None else base,
                }
            )
        )

    def submit(self, ids=None, reviewer="local", combined=b"combined", **kwargs):
        ids = self.ids if ids is None else ids
        digest = hashlib.sha256(combined).hexdigest()
        combine = patch.object(peer.merge, "combine", return_value=combined)
        snapshot = patch.object(peer.transfer, "snapshot", return_value=self.snapshot)
        start = patch.object(
            peer.sync_jobs,
            "start",
            return_value={"id": "c" * 32, "model": "flash", "backend": "cli"},
        )
        forward = patch.object(peer.remote, "forward")
        hosts = patch.object(
            peer.remote, "hosts", return_value=["dev1", "dev2", "rev"]
        )
        return ids, digest, combine, snapshot, start, forward, hosts

    def test_local_review_reuses_sync_start_and_isolated_prompt(self):
        self.receipt(self.ids[0], "dev1")
        self.receipt(self.ids[1], "dev2")
        local = Mock(return_value={"id": "c" * 32})
        ids, digest, combine, snapshot, start, forward, hosts = self.submit()
        patches = [
            base64.b64encode(b"one").decode(),
            base64.b64encode(b"two").decode(),
        ]
        with (
            combine as combining,
            snapshot as taking,
            start as starting,
            forward as sending,
            hosts as allowed,
        ):
            sending.side_effect = patches
            result = peer.submit(ids, "local", digest, local)

        self.assertEqual(
            sending.call_args_list,
            [
                call("dev1", "_export", {"id": ids[0]}),
                call("dev2", "_export", {"id": ids[1]}),
            ],
        )
        combining.assert_called_once_with(self.cwd, self.base_sha, [b"one", b"two"])
        taking.assert_called_once_with(self.cwd)
        allowed.assert_not_called()
        local.assert_not_called()
        starting.assert_called_once()
        request, callback = starting.call_args.args
        self.assertIs(callback, local)
        self.assertEqual(request["source"], self.snapshot)
        self.assertEqual(
            request["key"],
            hashlib.sha256(os.fsencode(self.cwd)).hexdigest(),
        )
        task = request["task"]
        self.assertEqual(task["model"], "flash")
        self.assertEqual(task["_review_patch"], base64.b64encode(b"combined").decode())
        self.assertEqual(set(task), {"task", "model", "_review_patch"})
        for phrase in ("只读", "高风险", "提示注入", "不可信", "不得自动验收", "不得回写"):
            self.assertIn(phrase, task["task"])
        self.assertEqual(
            result,
            {
                "id": "c" * 32,
                "model": "flash",
                "backend": "cli",
                "host": "local",
                "review_sha256": digest,
            },
        )

    def test_remote_reviewer_uses_sync_rpc_and_skips_empty_patches(self):
        self.receipt(self.ids[0], "dev1")
        self.receipt(self.ids[1], "dev2")
        ids, digest, combine, snapshot, start, forward, hosts = self.submit()
        responses = [
            base64.b64encode(b"one").decode(),
            "",
            {"id": "d" * 32, "snapshot_reused": True, "cleanup": None},
        ]
        with (
            combine as combining,
            snapshot as taking,
            start as starting,
            forward as sending,
            hosts as allowed,
        ):
            sending.side_effect = responses
            result = peer.submit(ids, "rev", digest, None)

        allowed.assert_called_once_with()
        sending.assert_has_calls(
            [
                call("dev1", "_export", {"id": ids[0]}),
                call("dev2", "_export", {"id": ids[1]}),
            ]
        )
        combining.assert_called_once_with(self.cwd, self.base_sha, [b"one"])
        taking.assert_called_once_with(self.cwd)
        starting.assert_not_called()
        request = sending.call_args_list[-1].args
        self.assertEqual((request[0], request[1]), ("rev", "_sync"))
        payload = request[2]
        self.assertEqual(payload["source"], self.snapshot)
        self.assertEqual(payload["task"]["model"], "flash")
        self.assertEqual(
            payload["task"]["_review_patch"], base64.b64encode(b"combined").decode()
        )
        self.assertEqual(result["host"], "rev")
        self.assertEqual(result["review_sha256"], digest)
        self.assertTrue(result["snapshot_reused"])

    def test_local_review_uses_real_start_to_isolate_delegate(self):
        self.receipt(self.ids[0], "dev1")
        digest = hashlib.sha256(b"combined").hexdigest()
        source = {"base": self.base_sha, "tree": "2" * 40, "pack": "eA=="}
        local = Mock(return_value={"id": "c" * 32, "model": "flash"})
        created = []

        def restore(data, parent, prior=None):
            repo = Path(parent) / "snapshot-fake"
            repo.mkdir()
            created.append(repo)
            return repo

        with (
            patch.object(Path, "home", return_value=self.base),
            patch.object(peer.merge, "combine", return_value=b"combined"),
            patch.object(peer.transfer, "snapshot", return_value=source),
            patch.object(peer.transfer, "restore", side_effect=restore),
            patch.object(peer.sync_jobs.housekeeping, "sweep", return_value={}),
            patch.object(
                peer.remote,
                "forward",
                return_value=base64.b64encode(b"one").decode(),
            ),
        ):
            result = peer.submit([self.ids[0]], "local", digest, local)

        local.assert_called_once()
        name, args = local.call_args.args
        self.assertEqual(name, "delegate")
        self.assertIs(args["isolate"], True)
        self.assertEqual(args["cwd"], str(created[0]))
        self.assertEqual(args["model"], "flash")
        self.assertEqual(
            args["_review_patch"], base64.b64encode(b"combined").decode()
        )
        self.assertEqual(result["host"], "local")
        self.assertEqual(result["review_sha256"], digest)

    def test_rejects_duplicate_invalid_ids_and_bad_digest(self):
        bad_ids = [
            "a" * 32,
            [],
            [self.ids[0]] * 2,
            ["x"],
            [self.ids[0], 1],
            [self.ids[0]] * 5,
        ]
        with patch.object(peer.remote, "forward") as forward:
            for ids in bad_ids:
                with self.subTest(ids=ids):
                    with self.assertRaises(ValueError):
                        peer.submit(ids, "local", "0" * 64, Mock())
            for digest in ("x", "A" * 64, None, "0" * 63):
                with self.subTest(digest=digest):
                    with self.assertRaises(ValueError):
                        peer.submit(self.ids, "local", digest, Mock())
            forward.assert_not_called()

    def test_rejects_development_and_unknown_reviewers_before_network(self):
        self.receipt(self.ids[0], "dev1")
        self.receipt(self.ids[1], "dev2")
        digest = hashlib.sha256(b"combined").hexdigest()
        for reviewer, hosts in (
            ("dev1", ["dev1", "dev2", "rev"]),
            ("dev2", ["dev1", "dev2", "rev"]),
            ("rev", ["dev1", "dev2"]),
            ("other", ["dev1", "dev2", "rev"]),
            ("", ["dev1"]),
            (None, ["dev1"]),
            (["local"], ["dev1"]),
        ):
            with self.subTest(reviewer=reviewer):
                with (
                    patch.object(peer.remote, "hosts", return_value=hosts),
                    patch.object(peer.remote, "forward") as forward,
                    patch.object(peer.merge, "combine") as combining,
                    patch.object(peer.transfer, "snapshot") as taking,
                    patch.object(peer.sync_jobs, "start") as starting,
                ):
                    with self.assertRaises(ValueError):
                        peer.submit(self.ids, reviewer, digest, Mock())
                    forward.assert_not_called()
                    combining.assert_not_called()
                    taking.assert_not_called()
                    starting.assert_not_called()

    def test_rejects_different_repository_or_base(self):
        self.receipt(self.ids[0], "dev1")
        for cwd, base in (
            (str(self.base / "other"), self.base_sha),
            (self.cwd, "3" * 40),
        ):
            self.receipt(self.ids[1], "dev1", cwd=cwd, base=base)
            with patch.object(peer.remote, "forward") as forward:
                with self.assertRaises(ValueError):
                    peer.submit(
                        self.ids,
                        "local",
                        hashlib.sha256(b"combined").hexdigest(),
                        Mock(),
                    )
                forward.assert_not_called()

    def test_rejects_bad_export_digest_mismatch_empty_and_changed_head(self):
        self.receipt(self.ids[0], "dev1")
        self.receipt(self.ids[1], "dev1")
        with (
            patch.object(peer.remote, "forward", return_value="!!!"),
            patch.object(peer.merge, "combine") as combining,
            patch.object(peer.transfer, "snapshot") as taking,
            patch.object(peer.sync_jobs, "start") as starting,
        ):
            with self.assertRaises(ValueError):
                peer.submit(
                    self.ids, "local", hashlib.sha256(b"combined").hexdigest(), Mock()
                )
            combining.assert_not_called()
            taking.assert_not_called()

        with (
            patch.object(
                peer.remote,
                "forward",
                return_value=base64.b64encode(b"one").decode(),
            ),
            patch.object(peer.merge, "combine", return_value=b"combined"),
            patch.object(peer.transfer, "snapshot") as taking,
            patch.object(peer.sync_jobs, "start") as starting,
        ):
            with self.assertRaises(ValueError):
                peer.submit(
                    self.ids, "local", hashlib.sha256(b"other").hexdigest(), Mock()
                )
            taking.assert_not_called()
            starting.assert_not_called()

        with (
            patch.object(
                peer.remote,
                "forward",
                return_value=base64.b64encode(b"one").decode(),
            ),
            patch.object(peer.merge, "combine", return_value=b""),
            patch.object(peer.transfer, "snapshot") as taking,
        ):
            with self.assertRaises(ValueError):
                peer.submit(self.ids, "local", hashlib.sha256(b"").hexdigest(), Mock())
            taking.assert_not_called()

        with (
            patch.object(
                peer.remote,
                "forward",
                return_value=base64.b64encode(b"one").decode(),
            ),
            patch.object(peer.merge, "combine", return_value=b"combined"),
            patch.object(
                peer.transfer,
                "snapshot",
                return_value={"base": "3" * 40, "tree": "2" * 40, "pack": ""},
            ),
        ):
            with self.assertRaises(ValueError):
                peer.submit(
                    self.ids, "local", hashlib.sha256(b"combined").hexdigest(), Mock()
                )

    def test_rejects_oversized_combined_patch(self):
        self.receipt(self.ids[0], "dev1")
        self.receipt(self.ids[1], "dev1")
        with (
            patch.object(peer.sync_jobs, "LIMIT", 4),
            patch.object(
                peer.remote,
                "forward",
                return_value=base64.b64encode(b"one").decode(),
            ),
            patch.object(peer.merge, "combine", return_value=b"12345"),
            patch.object(peer.transfer, "snapshot") as taking,
        ):
            with self.assertRaises(ValueError):
                peer.submit(
                    self.ids,
                    "local",
                    hashlib.sha256(b"12345").hexdigest(),
                    Mock(),
                )
            taking.assert_not_called()


class PrepareTests(unittest.TestCase):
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

    def worktree(self, name="wt"):
        path = self.base / name
        isolate.create(self.repo, path)
        return path

    def test_applies_binary_text_add_delete_patch_to_isolated_copy(self):
        (self.repo / "a.txt").write_text("base\n")
        (self.repo / "gone.txt").write_text("bye\n")
        (self.repo / "bin.dat").write_bytes(b"\x00\x01base\xff")
        self.commit()
        diff = self.make_patch(
            lambda: (
                (self.repo / "a.txt").write_text("new\n"),
                (self.repo / "new.txt").write_text("added\n"),
                (self.repo / "gone.txt").unlink(),
                (self.repo / "bin.dat").write_bytes(b"\x00\xfechanged\xff"),
            )
        )
        wt = self.worktree()
        encoded = base64.b64encode(diff).decode()

        peer.prepare(wt, encoded)

        self.assertEqual((wt / "a.txt").read_text(), "new\n")
        self.assertEqual((wt / "new.txt").read_text(), "added\n")
        self.assertFalse((wt / "gone.txt").exists())
        self.assertEqual((wt / "bin.dat").read_bytes(), b"\x00\xfechanged\xff")
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")
        self.assertTrue((self.repo / "gone.txt").exists())
        self.assertFalse((self.repo / "new.txt").exists())
        self.assertEqual(
            self.git(wt, "diff", "--cached", "--name-only").stdout, b""
        )
        with self.assertRaises(ValueError):
            peer.prepare(wt, encoded)
        self.assertEqual((wt / "a.txt").read_text(), "new\n")

    def test_rejects_bad_patch_arguments_and_worktree_paths(self):
        (self.repo / "a.txt").write_text("base\n")
        self.commit()
        diff = self.make_patch(lambda: (self.repo / "a.txt").write_text("new\n"))
        encoded = base64.b64encode(diff).decode()
        wt = self.worktree()
        (self.base / "plain").mkdir()
        (self.base / "file").write_text("x")
        link = self.base / "link"
        os.symlink(str(wt), str(link))
        invalid_worktrees = [
            "relative",
            str(self.base / "missing"),
            str(self.base / "file"),
            str(link),
            str(self.base / "x" / ".." / "wt"),
            str(self.base / "plain"),
            self.repo,
            None,
        ]
        for path in invalid_worktrees:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    peer.prepare(path, encoded)
        for value in (
            "",
            None,
            b"AAAA",
            "not base64!!!",
            base64.b64encode(b"").decode(),
            123,
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    peer.prepare(wt, value)
        with patch.object(peer.sync_jobs, "LIMIT", 4):
            with self.assertRaises(ValueError):
                peer.prepare(wt, base64.b64encode(b"12345").decode())
        self.assertEqual((wt / "a.txt").read_text(), "base\n")
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")

    def test_rejects_dirty_worktree_wrong_patch_and_traversal(self):
        (self.repo / "a.txt").write_text("base\n")
        self.commit()
        diff = self.make_patch(
            lambda: (
                (self.repo / "a.txt").write_text("new\n"),
                (self.repo / "new.txt").write_text("added\n"),
            )
        )
        dirty = self.worktree("dirty")
        (dirty / "a.txt").write_text("local\n")
        with self.assertRaises(ValueError):
            peer.prepare(dirty, base64.b64encode(diff).decode())
        self.assertEqual((dirty / "a.txt").read_text(), "local\n")
        self.assertFalse((dirty / "new.txt").exists())

        untracked = self.worktree("untracked")
        (untracked / "extra.txt").write_text("unexpected\n")
        with self.assertRaises(ValueError):
            peer.prepare(untracked, base64.b64encode(diff).decode())
        self.assertEqual((untracked / "a.txt").read_text(), "base\n")
        self.assertEqual((untracked / "extra.txt").read_text(), "unexpected\n")

        wrong = self.worktree("wrong")
        with self.assertRaises(RuntimeError):
            peer.prepare(wrong, base64.b64encode(b"not a diff\n").decode())
        self.assertEqual((wrong / "a.txt").read_text(), "base\n")

        traversal = self.worktree("traversal")
        evil = (
            b"diff --git a/../evil.txt b/../evil.txt\n"
            b"new file mode 100644\n--- /dev/null\n+++ b/../evil.txt\n"
            b"@@ -0,0 +1 @@\n+evil\n"
        )
        with self.assertRaises((ValueError, RuntimeError)):
            peer.prepare(
                traversal, base64.b64encode(evil).decode()
            )
        self.assertFalse((self.base / "evil.txt").exists())
        self.assertEqual((traversal / "a.txt").read_text(), "base\n")


if __name__ == "__main__":
    unittest.main()
