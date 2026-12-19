import base64
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import integration
import isolate
import merge
import sync_jobs as sync

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


class StartTests(unittest.TestCase):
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
        self.combined = b"combined"
        self.digest = hashlib.sha256(self.combined).hexdigest()
        for job, host in zip(self.ids, ("dev1", "dev2")):
            (self.receipts / job).write_text(
                json.dumps({"host": host, "cwd": self.cwd, "base": self.base_sha})
            )

    def args(self, **updates):
        args = {
            "ids": self.ids,
            "sha256": self.digest,
            "verify": ["python3", "-c", "pass"],
        }
        args.update(updates)
        return args

    def test_refetches_combines_and_starts_isolated_verification(self):
        local = Mock(return_value={"id": "c" * 32})
        with (
            patch.object(
                sync.remote,
                "forward",
                side_effect=[
                    base64.b64encode(b"one").decode(),
                    base64.b64encode(b"two").decode(),
                ],
            ) as forward,
            patch.object(integration.merge, "combine", return_value=self.combined) as combine,
        ):
            handle = integration.start(
                self.args(verify_timeout=9, max_repairs=2), local
            )
        self.assertEqual(handle, {"id": "c" * 32})
        self.assertEqual(
            forward.call_args_list,
            [
                call("dev1", "_export", {"id": self.ids[0]}),
                call("dev2", "_export", {"id": self.ids[1]}),
            ],
        )
        combine.assert_called_once_with(self.cwd, self.base_sha, [b"one", b"two"])
        local.assert_called_once()
        name, task = local.call_args.args
        self.assertEqual(name, "delegate")
        self.assertEqual(
            set(task),
            {
                "cwd",
                "task",
                "isolate",
                "model",
                "verify",
                "_integration",
                "_review_patch",
                "verify_timeout",
                "max_repairs",
            },
        )
        self.assertEqual(task["cwd"], self.cwd)
        self.assertEqual(task["isolate"], True)
        self.assertEqual(task["model"], "flash")
        self.assertEqual(task["verify"], ["python3", "-c", "pass"])
        self.assertEqual(task["verify_timeout"], 9.0)
        self.assertEqual(task["max_repairs"], 2)
        self.assertEqual(
            task["_integration"],
            {"ids": self.ids, "sha256": self.digest, "base": self.base_sha},
        )
        self.assertEqual(
            task["_review_patch"], base64.b64encode(self.combined).decode()
        )
        self.assertIsInstance(task["task"], str)
        self.assertTrue(task["task"].strip())

    def test_optional_fields_are_omitted(self):
        local = Mock(return_value={"id": "c" * 32})
        with (
            patch.object(sync.remote, "forward", return_value=base64.b64encode(b"one").decode()),
            patch.object(integration.merge, "combine", return_value=self.combined),
        ):
            integration.start(self.args(ids=[self.ids[0]]), local)
        task = local.call_args.args[1]
        self.assertNotIn("verify_timeout", task)
        self.assertNotIn("max_repairs", task)

    def test_rejects_empty_changed_digest_and_invalid_inputs_before_launch(self):
        local = Mock()
        combine = patch.object(integration.merge, "combine")
        with patch.object(
            sync.remote, "forward", return_value=base64.b64encode(b"one").decode()
        ), combine as combining:
            combining.return_value = b""
            with self.assertRaises(ValueError):
                integration.start(self.args(sha256=hashlib.sha256(b"").hexdigest()), local)
            combining.return_value = b"other"
            with self.assertRaises(ValueError):
                integration.start(self.args(), local)
        local.assert_not_called()

        for bad in (
            self.args(ids=[]),
            self.args(ids=[self.ids[0]] * 2),
            self.args(sha256="x"),
            self.args(verify=[]),
            self.args(verify="echo ok"),
            self.args(verify_timeout=True),
            self.args(max_repairs=3),
            self.args(extra=True),
            {},
        ):
            with self.subTest(bad=bad):
                with patch.object(sync.remote, "forward") as forward:
                    with self.assertRaises(ValueError):
                        integration.start(bad, local)
                    forward.assert_not_called()
        with self.assertRaises(TypeError):
            integration.start(self.args(), None)
        local.assert_not_called()

    def test_rejects_invalid_handle_and_bad_export(self):
        with (
            patch.object(sync.remote, "forward", return_value="!!!"),
            patch.object(integration.merge, "combine") as combine,
        ):
            with self.assertRaises(ValueError):
                integration.start(self.args(), Mock())
            combine.assert_not_called()
        with (
            patch.object(
                sync.remote, "forward", return_value=base64.b64encode(b"one").decode()
            ),
            patch.object(integration.merge, "combine", return_value=self.combined),
        ):
            with self.assertRaises(ValueError):
                integration.start(self.args(), Mock(return_value=None))


class ApplyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, GIT_ENV).start()
        self.repo = self.work / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("base\n")
        self.base = self.commit()
        self.original = self.make_patch(
            lambda: (self.repo / "a.txt").write_text("original\n")
        )
        self.worktree = self.work / "wt"
        isolate.create(self.repo, self.worktree)
        merge.apply(self.worktree, self.base, self.original)
        (self.worktree / "a.txt").write_text("final\n")
        self.final = isolate.diff(self.worktree, self.base)
        self.final_sha = hashlib.sha256(self.final).hexdigest()
        self.original_sha = hashlib.sha256(self.original).hexdigest()

        self.receipts = self.work / "receipts"
        self.receipts.mkdir()
        patch.object(sync, "RECEIPTS", self.receipts).start()
        self.id = "a" * 32
        self.remote_original = self.original
        self.forward = patch.object(sync.remote, "forward").start()
        self.forward.return_value = base64.b64encode(self.remote_original).decode()
        (self.receipts / self.id).write_text(
            json.dumps(
                {"host": "dev1", "cwd": str(self.repo), "base": self.base}
            )
        )
        self.folder = self.work / "job"
        self.folder.mkdir()
        self.write_meta()
        self.result = {
            "status": "completed",
            "verification": {"status": "passed", "exit": 0, "duration_ms": 1},
            "verified_sha256": self.final_sha,
        }
        self.write_result()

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

    def write_meta(self, **updates):
        meta = {
            "cwd": str(self.repo),
            "base": self.base,
            "worktree": str(self.worktree),
            "integration": {
                "ids": [self.id],
                "sha256": self.original_sha,
                "base": self.base,
            },
        }
        meta.update(updates)
        (self.folder / "meta").write_text(json.dumps(meta))

    def write_result(self, **updates):
        result = dict(self.result, **updates)
        (self.folder / "result").write_text(json.dumps(result))

    def test_applies_verified_final_patch_after_rechecking_source(self):
        data = integration.apply(
            {"id": self.id, "apply_sha256": self.final_sha}, self.folder
        )
        self.assertEqual((self.repo / "a.txt").read_text(), "final\n")
        self.assertEqual(data["sha256"], self.final_sha)
        self.assertEqual(data["base"], self.base)
        self.assertEqual(data["ids"], [self.id])
        self.assertEqual(data["bytes"], len(self.final))
        self.assertTrue(data["applied"])
        self.forward.assert_called_once_with("dev1", "_export", {"id": self.id})
        self.assertNotEqual(self.original_sha, self.final_sha)

    def test_rejects_changed_remote_patch_and_changed_worktree(self):
        other = self.make_patch(
            lambda: (self.repo / "a.txt").write_text("remote\n")
        )
        self.forward.return_value = base64.b64encode(other).decode()
        with self.assertRaises(ValueError):
            integration.apply(
                {"id": self.id, "apply_sha256": self.final_sha}, self.folder
            )
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")
        self.forward.return_value = base64.b64encode(self.original).decode()

        (self.worktree / "a.txt").write_text("tampered\n")
        with self.assertRaises(ValueError):
            integration.apply(
                {"id": self.id, "apply_sha256": self.final_sha}, self.folder
            )
        self.assertEqual((self.repo / "a.txt").read_text(), "base\n")

    def test_rejects_unfinished_failed_or_mismatched_verification(self):
        cases = [
            ({"status": "failed"}, {"verification": {"status": "passed"}}),
            ({}, {"verification": {"status": "failed"}}),
            ({}, {"verification": {"status": "skipped"}}),
            ({}, {"verification": {}}),
            ({"verified_sha256": "f" * 64}, {}),
            ({"verified_sha256": "x"}, {}),
            ({"verified_sha256": None}, {}),
        ]
        for result_update, extra in cases:
            with self.subTest(result=result_update, extra=extra):
                result = dict(
                    self.result,
                    **result_update,
                    **{
                        k: v
                        for k, v in extra.items()
                        if k != "verification"
                    },
                )
                if "verification" in extra:
                    result["verification"] = extra["verification"]
                (self.folder / "result").write_text(json.dumps(result))
                self.forward.reset_mock()
                with self.assertRaises(ValueError):
                    integration.apply(
                        {"id": self.id, "apply_sha256": self.final_sha}, self.folder
                    )
                self.forward.assert_not_called()
        self.write_result()
        with self.assertRaises(ValueError):
            integration.apply(
                {"id": self.id, "apply_sha256": "e" * 64}, self.folder
            )

    def test_rejects_invalid_metadata_and_arguments(self):
        self.write_meta(
            integration={
                "ids": [self.id],
                "sha256": self.original_sha,
                "base": "2" * 40,
            }
        )
        with self.assertRaises(ValueError):
            integration.apply(
                {"id": self.id, "apply_sha256": self.final_sha}, self.folder
            )
        self.write_meta()

        for args in (
            {},
            {"id": self.id},
            {"apply_sha256": self.final_sha},
            {"id": "x", "apply_sha256": self.final_sha},
            {"id": self.id, "apply_sha256": "x"},
            {"id": self.id, "apply_sha256": self.final_sha, "extra": 1},
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    integration.apply(args, self.folder)

        (self.folder / "meta").write_text("{")
        with self.assertRaises(ValueError):
            integration.apply(
                {"id": self.id, "apply_sha256": self.final_sha}, self.folder
            )
        self.write_meta()
        (self.folder / "result").unlink()
        with self.assertRaises(ValueError):
            integration.apply(
                {"id": self.id, "apply_sha256": self.final_sha}, self.folder
            )


if __name__ == "__main__":
    unittest.main()
