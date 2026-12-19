import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import isolate
import lifecycle
import repair
import verify
import worker


class CaptureStdin(io.BytesIO):
    def __exit__(self, *exc):
        self.data = self.getvalue()
        self.close()


def summary(tokens=1, text="done", session="ses_v", tools=1):
    return {
        "session": session,
        "text": text,
        "error": None,
        "tokens": {
            "input": tokens,
            "output": 0,
            "reasoning": 0,
            "cache_read": 0,
            "cache_write": 0,
        },
        "tools": tools,
        "finished": True,
    }


class RepairHelpersTest(unittest.TestCase):
    def test_max_repairs_validation(self):
        self.assertEqual(repair.max_repairs(0), 0)
        self.assertEqual(repair.max_repairs(2), 2)
        for bad in (True, False, -1, 3, 1.5, "1", None):
            with self.assertRaises(ValueError):
                repair.max_repairs(bad)

    def test_sanitize_redacts_and_bounds_feedback(self):
        secret = "hunter2"
        text = (
            "\x1b[31mAuthorization: Bearer abcdef123456\x1b[0m\n"
            + ("password=%s token=sekret123 \r\n" % secret)
            + "https://user:pass@example.invalid/x\n"
            + "x" * 10000
        )
        cleaned = repair.sanitize(text)
        self.assertLessEqual(len(cleaned), repair.MAX_FEEDBACK)
        self.assertNotIn("hunter2", cleaned)
        self.assertNotIn("sekret123", cleaned)
        self.assertNotIn("abcdef123456", cleaned)
        self.assertNotIn("user:pass", cleaned)
        self.assertNotIn("\x1b", cleaned)
        self.assertIn("<redacted>", cleaned)
        self.assertEqual(repair.sanitize(123), "")
        self.assertEqual(repair.sanitize("abc", 0), "")
        self.assertEqual(len(repair.sanitize("x" * 5000, 100)), 100)

    def test_prompt_contains_sanitized_feedback(self):
        text = repair.prompt(1, 2, 3, "token=abc\nfailed test")
        self.assertIn("退出码 3", text)
        self.assertIn("1/2", text)
        self.assertNotIn("abc", text)
        self.assertIn("failed test", text)
        self.assertLessEqual(len(text), repair.MAX_FEEDBACK + 400)


class VerifyEvidenceTest(unittest.TestCase):
    def test_output_is_transient_and_not_in_evidence_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ev = verify.run(
                [sys.executable, "-c", "print('token=abc123'); raise SystemExit(5)"],
                base,
                base,
                10, capture=True,
            )
            self.assertIsInstance(ev, dict)
            self.assertEqual((ev["status"], ev["exit"]), ("failed", 5))
            self.assertNotIn("output", ev)
            self.assertNotIn("abc123", json.dumps(ev))
            self.assertIn("abc123", ev.output)

            default = verify.run(
                [sys.executable, "-c", "print('private'); raise SystemExit(1)"], base, base
            )
            self.assertEqual(default.output, "")
            passed = verify.run(
                [sys.executable, "-c", "print('token=abc123')"], base, base, 10
            )
            self.assertEqual(passed["status"], "passed")
            self.assertEqual(getattr(passed, "output", ""), "")


class WorkerRepairTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        base = Path(tmp.name)
        self.folder = base / "job"
        self.project = base / "project"
        self.folder.mkdir()
        self.project.mkdir()
        (self.folder / "events").write_text("")

    def run_job(self, meta, execute, summaries, verify_run=None):
        meta = {
            "cwd": str(self.project),
            "model": "flash",
            "backend": "cli",
            "archive_owned": True,
            "session": "ses_v",
            **meta,
        }
        (self.folder / "meta").write_text(json.dumps(meta))
        with patch.object(worker.archive, "set_archived", return_value={"status":"success"}), patch.object(worker.sys, "stdin", io.StringIO("[]")), patch.object(
            worker, "execute", side_effect=execute
        ) as run_execute, patch.object(
            worker, "summarize", side_effect=summaries
        ):
            if verify_run is not None:
                patcher = patch.object(worker.verify, "run", side_effect=verify_run)
                patcher.start()
                self.addCleanup(patcher.stop)
            worker.run(self.folder)
        self.execute = run_execute
        return json.loads((self.folder / "result").read_text())

    def test_successful_repair_resumes_session_with_bounded_feedback(self):
        marker = self.project / "fixed"
        script = (
            "import pathlib, sys; "
            "print('token=sekret123'); print('x' * 5000); "
            "sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 7)"
        )
        calls = []

        def fake_execute(args, folder):
            calls.append(args)
            if len(calls) == 2:
                marker.write_text("ok")
            return 0

        result = self.run_job(
            {
                "verify": [sys.executable, "-c", script, str(marker)],
                "verify_timeout": 10,
                "max_repairs": 2,
            },
            fake_execute,
            [summary(tokens=10, text="first"), summary(tokens=5, text="second")],
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_status"], "completed")
        self.assertEqual(result["verification"]["status"], "passed")
        self.assertEqual(result["repairs"], 1)
        self.assertEqual(result["tokens"]["input"], 15)
        self.assertEqual(result["tools"], 2)
        self.assertEqual(result["text"], "second")
        self.assertEqual(len(calls), 2)
        self.assertIn("--session", calls[1])
        self.assertEqual(calls[1][calls[1].index("--session") + 1], "ses_v")
        prompt = calls[1][-1]
        self.assertIn("退出码 7", prompt)
        self.assertNotIn("sekret123", prompt)
        self.assertLess(len(prompt), 3000)
        self.assertTrue((self.folder / "events.0").exists())
        for name in ("result", "verification", "execution"):
            text = (self.folder / name).read_text()
            self.assertNotIn("sekret123", text)
            self.assertNotIn("x" * 500, text)

    def test_repairs_stop_at_limit_and_keep_usage(self):
        calls = []

        def fake_execute(args, folder):
            calls.append(args)
            return 0

        result = self.run_job(
            {
                "verify": [sys.executable, "-c", "raise SystemExit(2)"],
                "max_repairs": 2,
            },
            fake_execute,
            [
                summary(tokens=1, text="zero"),
                summary(tokens=2, text="one"),
                summary(tokens=3, text="two"),
            ],
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["model_status"], "completed")
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertEqual(result["verification"]["exit"], 2)
        self.assertEqual(result["repairs"], 2)
        self.assertEqual(result["tokens"]["input"], 6)
        self.assertEqual(result["text"], "two")
        self.assertEqual(len(calls), 3)
        self.assertIn("第 1/2 次", calls[1][-1])
        self.assertIn("第 2/2 次", calls[2][-1])
        self.assertTrue((self.folder / "events.0").exists())
        self.assertTrue((self.folder / "events.1").exists())

    def test_timeout_cancel_and_start_error_do_not_repair(self):
        with patch.object(lifecycle, "GRACE", 0.1):
            result = self.run_job(
                {
                    "verify": [
                        sys.executable,
                        "-c",
                        "import time; time.sleep(5)",
                    ],
                    "verify_timeout": 0.1,
                    "max_repairs": 2,
                },
                [0],
                [summary()],
            )
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["verification"]["status"], "timeout")
        self.assertEqual(result["repairs"], 0)
        self.assertEqual(self.execute.call_count, 1)

        (self.folder / "verification").unlink()
        result = self.run_job(
            {
                "verify": ["no-such-command-for-repair"],
                "max_repairs": 2,
            },
            [0],
            [summary()],
        )
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["verification"]["exit"])
        self.assertEqual(result["repairs"], 0)
        self.assertEqual(self.execute.call_count, 1)

        (self.folder / "cancel").write_text("")
        result = self.run_job(
            {
                "verify": [sys.executable, "-c", "pass"],
                "max_repairs": 2,
            },
            [0],
            [summary()],
        )
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["verification"]["status"], "cancelled")
        self.assertEqual(result["repairs"], 0)
        self.assertEqual(self.execute.call_count, 1)

    def test_failed_repair_round_stops_and_preserves_usage(self):
        result = self.run_job(
            {
                "verify": [sys.executable, "-c", "raise SystemExit(1)"],
                "max_repairs": 2,
            },
            [0, "timeout"],
            [summary(tokens=4), summary(tokens=6)],
        )
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["model_status"], "timeout")
        self.assertEqual(result["verification"]["status"], "skipped")
        self.assertEqual(result["repairs"], 1)
        self.assertEqual(result["tokens"]["input"], 10)
        self.assertEqual(self.execute.call_count, 2)

        (self.folder / "result").unlink()
        (self.folder / "verification").unlink()

        def boom(args, folder):
            if len(boom.calls):
                raise RuntimeError("boom")
            boom.calls.append(args)
            return 0

        boom.calls = []
        result = self.run_job(
            {
                "verify": [sys.executable, "-c", "raise SystemExit(1)"],
                "max_repairs": 2,
            },
            boom,
            [summary(tokens=3)],
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "RuntimeError")
        self.assertEqual(result["repairs"], 1)
        self.assertEqual(result["tokens"]["input"], 3)
        self.assertEqual(result["verification"]["status"], "skipped")

    def test_patched_verify_dict_output_is_sanitized_not_persisted(self):
        def fake_verify(command, cwd, folder, timeout, **kwargs):
            return {
                "status": "failed",
                "exit": 3,
                "duration_ms": 1,
                "output": "password=hunter2\nissue",
            }

        calls = []

        def fake_execute(args, folder):
            calls.append(args)
            return 0

        result = self.run_job(
            {"verify": ["check"], "max_repairs": 1},
            fake_execute,
            [summary(tokens=1), summary(tokens=2)],
            verify_run=fake_verify,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["repairs"], 1)
        self.assertIn("issue", calls[1][-1])
        self.assertNotIn("hunter2", calls[1][-1])
        for name in ("result", "verification", "execution"):
            text = (self.folder / name).read_text()
            self.assertNotIn("hunter2", text)
            self.assertNotIn("issue", text)

    def test_external_session_never_repairs(self):
        result = self.run_job(
            {"verify": [sys.executable, "-c", "raise SystemExit(3)"],
             "max_repairs": 1, "archive_owned": False},
            [0], [summary()],
        )
        self.assertEqual(result["repairs"], 0)
        self.assertEqual(result["status"], "failed")

    def test_repairs_require_session(self):
        calls = []

        def fake_execute(args, folder):
            calls.append(args)
            return 0

        result = self.run_job(
            {
                "verify": [sys.executable, "-c", "raise SystemExit(1)"],
                "max_repairs": 2,
                "session": None,
            },
            fake_execute,
            [summary(session=None)],
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["repairs"], 0)
        self.assertEqual(len(calls), 1)


class DelegateRepairAndResumeTest(unittest.TestCase):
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
        self.launched = []
        self.git_dir = patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
        self.git_dir.start()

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

    def add_job(self, meta, result="completed", session="ses_old"):
        folder = self.root / uuid.uuid4().hex
        folder.mkdir()
        (folder / "meta").write_text(json.dumps(meta))
        if result is not None:
            (folder / "result").write_text(
                json.dumps({"status": result, "session": session})
            )
        return folder.name

    def delegate(self, **extra):
        args = {"cwd": str(self.repo), "task": "continue work"}
        args.update(extra)
        with patch.object(
            worker.subprocess, "Popen", side_effect=self.fake_popen
        ):
            return worker.local_call("delegate", args)

    def test_delegate_max_repairs_validation_and_metadata(self):
        got = self.delegate(verify=["echo", "ok"])
        meta = json.loads((self.root / got["id"] / "meta").read_text())
        self.assertEqual(meta["max_repairs"], 0)
        got = self.delegate(verify=["echo", "ok"], max_repairs=2)
        meta = json.loads((self.root / got["id"] / "meta").read_text())
        self.assertEqual(meta["max_repairs"], 2)
        invalid = [
            {"max_repairs": 1},
            {"max_repairs": 0},
            {"verify": ["echo"], "max_repairs": -1},
            {"verify": ["echo"], "max_repairs": 3},
            {"verify": ["echo"], "max_repairs": True},
            {"verify": ["echo"], "max_repairs": 1.0},
            {"verify": ["echo"], "max_repairs": "1"},
        ]
        for extra in invalid:
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError):
                    self.delegate(**extra)
        schema = {t[0]: t[2] for t in worker.TOOLS}["delegate"]
        self.assertEqual(schema["max_repairs"]["minimum"], 0)
        self.assertEqual(schema["max_repairs"]["maximum"], 2)
        self.assertIn("resume", schema)
        self.assertNotIn("_resume_job", schema)

    def test_resume_isolated_job_reuses_worktree_and_session(self):
        base = self.make_repo(self.repo)
        wt = self.base / "worktree"
        isolate.create(self.repo, wt)
        original = self.add_job(
            {
                "cwd": str(self.repo),
                "worktree": str(wt),
                "base": base,
                "model": "flash",
                "backend": "cli",
                "archive_owned": False,
            }
        )
        (wt / "file.txt").write_text("changed\n")
        got = self.delegate(_resume_job=original)
        meta = json.loads((self.root / got["id"] / "meta").read_text())
        self.assertEqual(meta["worktree"], str(wt))
        self.assertEqual(meta["base"], base)
        self.assertEqual(meta["cwd"], str(self.repo))
        self.assertEqual(meta["session"], "ses_old")
        self.assertEqual(self.launched[0].kwargs["cwd"], str(wt))
        args = json.loads(self.launched[0].stdin.data)
        self.assertEqual(args[args.index("--session") + 1], "ses_old")

    def test_resume_validation_rejects_unsafe_requests(self):
        base = self.make_repo(self.repo)
        wt = self.base / "worktree"
        isolate.create(self.repo, wt)
        meta = {
            "cwd": str(self.repo),
            "worktree": str(wt),
            "base": base,
            "model": "flash",
            "archive_owned": False,
        }
        original = self.add_job(meta)
        for extra in (
            {"cwd": str(self.other)},
            {"session": "ses_other"},
            {"retry": original},
            {"resume": "b" * 32},
        ):
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError):
                    self.delegate(_resume_job=original, **extra)
        with self.assertRaisesRegex(ValueError, "sync forwarding"):
            self.delegate(resume=original)
        with self.assertRaises(ValueError):
            self.delegate(_resume_job="not-a-job")
        with self.assertRaises(ValueError):
            self.delegate(_resume_job=123)

        running = self.root / ("b" * 32)
        running.mkdir()
        (running / "meta").write_text(json.dumps(meta))
        (running / "result").write_text('{"status":"running"}')
        with self.assertRaisesRegex(ValueError, "not finished"):
            self.delegate(_resume_job=running.name)

        no_result = self.root / ("c" * 32)
        no_result.mkdir()
        (no_result / "meta").write_text(json.dumps(meta))
        with self.assertRaisesRegex(ValueError, "not finished"):
            self.delegate(_resume_job=no_result.name)

        other_repo = self.base / "other-repo"
        other_repo.mkdir()
        other_base = self.make_repo(other_repo)
        other_wt = self.base / "other-worktree"
        isolate.create(other_repo, other_wt)
        foreign = self.add_job(
            {
                "cwd": str(self.repo),
                "worktree": str(other_wt),
                "base": other_base,
                "model": "flash",
            }
        )
        with self.assertRaisesRegex(ValueError, "another repository"):
            self.delegate(_resume_job=foreign)

        (wt / "file.txt").write_text("committed\n")
        self.git(wt, "add", "file.txt")
        self.git(
            wt,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "changed baseline",
        )
        with self.assertRaisesRegex(ValueError, "baseline changed"):
            self.delegate(_resume_job=original)
        self.launched.clear()

        missing = self.base / "cleaned-worktree"
        isolate.create(self.repo, missing)
        cleaned = self.add_job({**meta, "worktree": str(missing)})
        (missing / "file.txt").unlink()
        self.git(self.repo, "worktree", "remove", "--force", str(missing))
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.delegate(_resume_job=cleaned)
        self.assertEqual(self.launched, [])


if __name__ == "__main__":
    unittest.main()
