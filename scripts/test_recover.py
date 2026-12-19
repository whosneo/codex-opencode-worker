import fcntl
import hashlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import isolate
import worker


class CaptureStdin(io.BytesIO):
    def __exit__(self, *exc):
        self.data = self.getvalue()
        self.close()


class RecoverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "jobs"
        self.repo = self.base / "repo"
        self.other = self.base / "other"
        for path in (self.root, self.repo, self.other):
            path.mkdir()
        patch.object(worker, "ROOT", self.root).start()
        patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
        ).start()
        self.launched = []

    def fake_popen(self, cmd, **kwargs):
        proc = Mock(cmd=cmd, kwargs=kwargs, stdin=CaptureStdin())
        self.launched.append(proc)
        return proc

    def git(self, cwd, *args):
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return result.stdout.decode().strip()

    def make_repo(self, path, content="base"):
        (path / "file.txt").write_text(content + "\n")
        self.git(path, "init", "-q")
        self.git(path, "add", "-A")
        self.git(
            path,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "initial",
        )
        return self.git(path, "rev-parse", "HEAD")

    def stale(self, folder, seconds=2000):
        stamp = time.time() - seconds
        os.utime(folder, (stamp, stamp))

    def add_job(self, meta, result="completed", session="ses_old", age=None):
        folder = self.root / uuid.uuid4().hex
        folder.mkdir()
        (folder / "meta").write_text(json.dumps(meta))
        if result is not None:
            (folder / "result").write_text(
                json.dumps({"status": result, "session": session})
            )
        if age is not None:
            self.stale(folder, age)
        return folder

    def lock_path(self, directory):
        key = hashlib.sha256(os.fsencode(os.path.realpath(str(directory)))).hexdigest()
        return self.root / (key + ".lock")

    def delegate(self, cwd=None, **extra):
        args = {"cwd": str(self.repo) if cwd is None else str(cwd), "task": "continue work"}
        args.update(extra)
        with patch.object(worker.subprocess, "Popen", side_effect=self.fake_popen):
            return worker.local_call("delegate", args)

    def isolated_fixture(self, repo=None, meta_extra=None):
        repo = self.repo if repo is None else repo
        if (repo / ".git").exists():
            base = self.git(repo, "rev-parse", "HEAD")
        else:
            base = self.make_repo(repo)
        worktree = self.base / ("wt-" + uuid.uuid4().hex)
        isolate.create(repo, worktree)
        meta = {
            "cwd": str(repo),
            "worktree": str(worktree),
            "base": base,
            "model": "flash",
            "backend": "cli",
            "archive_owned": False,
        }
        meta.update(meta_extra or {})
        job = self.add_job(meta, result=None, age=2000)
        return job, worktree, base, meta

    def test_stale_interrupted_job_resumes_with_fresh_session(self):
        old, worktree, base, meta = self.isolated_fixture()
        lock = self.lock_path(worktree)
        lock.write_text("999999")  # Unlocked file contents are not trusted as a PID.
        got = self.delegate(_resume_job=old.name)
        new_meta = json.loads((self.root / got["id"] / "meta").read_text())
        self.assertEqual(new_meta["worktree"], str(worktree))
        self.assertEqual(new_meta["base"], base)
        self.assertEqual(new_meta["cwd"], meta["cwd"])
        self.assertEqual(new_meta["resume_of"], old.name)
        self.assertIsNone(new_meta["session"])
        self.assertEqual(self.launched[0].kwargs["cwd"], str(worktree))
        args = json.loads(self.launched[0].stdin.data)
        self.assertNotIn("--session", args)
        self.assertFalse((old / "result").exists())

    def test_fresh_missing_result_is_not_resumed(self):
        old, _, _, _ = self.isolated_fixture()
        self.stale(old, 10)
        with self.assertRaisesRegex(ValueError, "not finished"):
            self.delegate(_resume_job=old.name)
        self.assertEqual(self.launched, [])

    def test_active_original_directory_lock_blocks_resume(self):
        old, worktree, _, _ = self.isolated_fixture()
        lock_path = self.lock_path(worktree)
        with lock_path.open("w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "active"):
                self.delegate(_resume_job=old.name)
        self.assertEqual(self.launched, [])

    def test_successor_blocks_resume(self):
        old, _, _, _ = self.isolated_fixture()
        (old / "successor").write_text("c" * 32)
        with self.assertRaisesRegex(ValueError, "successor"):
            self.delegate(_resume_job=old.name)
        self.assertEqual(self.launched, [])

    def test_peer_review_and_integration_resume_rejected(self):
        for extra in ({"peer_review": True}, {"integration": {"ids": [], "base": "a", "sha256": "b"}}):
            with self.subTest(extra=extra):
                old, _, _, _ = self.isolated_fixture(meta_extra=extra)
                with self.assertRaisesRegex(ValueError, "Peer review and integration"):
                    self.delegate(_resume_job=old.name)
        self.assertEqual(self.launched, [])

    def test_baseline_change_blocks_interrupted_resume(self):
        old, worktree, _, _ = self.isolated_fixture()
        (worktree / "file.txt").write_text("changed\n")
        self.git(worktree, "add", "file.txt")
        self.git(
            worktree,
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-qm", "new baseline",
        )
        with self.assertRaisesRegex(ValueError, "baseline changed"):
            self.delegate(_resume_job=old.name)
        self.assertEqual(self.launched, [])

    def test_sync_snapshot_resume_allowed_only_from_sync_flow(self):
        sources = self.root / "sources"
        sources.mkdir()
        snapshot = sources / "snapshot-test"
        snapshot.mkdir()
        old, worktree, base, _ = self.isolated_fixture(repo=snapshot)
        with self.assertRaisesRegex(ValueError, "sync resume"):
            self.delegate(cwd=snapshot, _resume_job=old.name)
        self.assertEqual(self.launched, [])
        got = self.delegate(cwd=snapshot, isolate=False, _resume_job=old.name)
        new_meta = json.loads((self.root / got["id"] / "meta").read_text())
        self.assertEqual(new_meta["worktree"], str(worktree))
        self.assertEqual(new_meta["base"], base)
        self.assertEqual(new_meta["resume_of"], old.name)
        self.assertIsNone(new_meta["session"])
        self.assertEqual(self.launched[0].kwargs["cwd"], str(worktree))
        args = json.loads(self.launched[0].stdin.data)
        self.assertNotIn("--session", args)

    def test_finished_resume_still_reuses_session(self):
        old, worktree, base, _ = self.isolated_fixture()
        (old / "result").write_text(json.dumps({"status": "completed", "session": "ses_old"}))
        got = self.delegate(_resume_job=old.name)
        new_meta = json.loads((self.root / got["id"] / "meta").read_text())
        self.assertEqual(new_meta["session"], "ses_old")
        self.assertEqual(new_meta["resume_of"], old.name)
        args = json.loads(self.launched[0].stdin.data)
        self.assertEqual(args[args.index("--session") + 1], "ses_old")

    def test_nonisolated_retry_records_predecessor_and_rejects_active_lock(self):
        prior = self.add_job(
            {"cwd": str(self.repo), "model": "flash", "failures": 0},
            result="failed",
        )
        got = self.delegate(retry=prior.name)
        meta = json.loads((self.root / got["id"] / "meta").read_text())
        self.assertEqual(meta["retry_of"], prior.name)
        self.assertEqual(meta["failures"], 1)

        other_prior = self.add_job(
            {"cwd": str(self.repo), "model": "flash", "failures": 0},
            result="failed",
        )
        with self.lock_path(self.repo).open("w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "active"):
                self.delegate(retry=other_prior.name)


if __name__ == "__main__":
    unittest.main()
