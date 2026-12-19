import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import isolate
import worker


def summary(session="ses_v", tokens=1, text="done", tools=1):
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


class CaptureStdin(io.BytesIO):
    def __exit__(self, *exc):
        self.data = self.getvalue()
        self.close()


class GitTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.base_dir = Path(tmp.name).resolve()
        env = patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
        env.start()

    def git(self, cwd, *args):
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return result.stdout.decode().strip()

    def make_repo(self, path):
        path.mkdir()
        (path / "file.txt").write_text("base\n")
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


class IntegrateDispatchAndSchemaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        self.root = Path(tmp.name).resolve() / "jobs"
        self.root.mkdir()
        patch.object(worker, "ROOT", self.root).start()

    def test_mcp_integrate_schema(self):
        tools = {name: (desc, props, req) for name, desc, props, req in worker.TOOLS}
        self.assertEqual(len(worker.TOOLS), 11)
        self.assertIn("integrate", tools)
        desc, props, req = tools["integrate"]
        self.assertIn("apply_sha256", desc)
        self.assertEqual(props["ids"]["minItems"], 1)
        self.assertEqual(props["ids"]["maxItems"], 4)
        self.assertEqual(props["verify"]["minItems"], 1)
        self.assertEqual(props["verify"]["maxItems"], 64)
        self.assertEqual(props["max_repairs"]["minimum"], 0)
        self.assertEqual(props["max_repairs"]["maximum"], 2)
        for key in (
            "ids",
            "sha256",
            "verify",
            "verify_timeout",
            "max_repairs",
            "id",
            "apply_sha256",
        ):
            self.assertIn(key, props)
        for internal in ("_integration", "_review_patch", "host"):
            self.assertNotIn(internal, props)
        self.assertEqual(req, [])

    def test_local_call_imports_integration_at_runtime(self):
        module = types.ModuleType("integration")
        module.start = Mock(return_value={"id": "c" * 32})
        module.apply = Mock(return_value={"applied": True})
        job = self.root / ("c" * 32)
        job.mkdir()
        with patch.dict(sys.modules, {"integration": module}):
            start_args = {
                "ids": ["a" * 32],
                "sha256": "b" * 64,
                "verify": ["true"],
            }
            self.assertEqual(worker.local_call("integrate", start_args), {"id": "c" * 32})
            called_args, callback = module.start.call_args.args
            self.assertEqual(called_args, start_args)
            self.assertIs(callback, worker.local_call)
            apply_args = {"id": job.name, "apply_sha256": "d" * 64}
            self.assertEqual(
                worker.local_call("integrate", apply_args), {"applied": True}
            )
            module.apply.assert_called_once_with(apply_args, job)
        self.assertFalse((job / "meta").exists())


class DelegateIntegrationTest(GitTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.base_dir / "jobs"
        self.repo = self.base_dir / "repo"
        self.root.mkdir()
        self.base = self.make_repo(self.repo)
        patch.object(worker, "ROOT", self.root).start()
        self.launched = []
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            if isinstance(cmd, list) and any(
                str(part).endswith("worker.py") for part in cmd
            ):
                return self.fake_popen(cmd, **kwargs)
            return real_popen(cmd, **kwargs)

        patch.object(worker.subprocess, "Popen", side_effect=fake_popen).start()

        def fake_checkout(folder, cwd):
            wt = self.base_dir / ("wt-" + folder.name)
            base = isolate.create(cwd, wt)
            return {"worktree": str(wt), "base": base}

        patch.object(worker.control, "checkout", side_effect=fake_checkout).start()

    def fake_popen(self, cmd, **kwargs):
        proc = Mock(cmd=cmd, kwargs=kwargs, stdin=CaptureStdin())
        self.launched.append(proc)
        return proc

    def patch_bytes(self, content="changed\n"):
        temp_wt = self.base_dir / "patch-source"
        isolate.create(self.repo, temp_wt)
        (temp_wt / "file.txt").write_text(content)
        patch = isolate.diff(temp_wt, self.base)
        self.git(self.repo, "worktree", "remove", "--force", str(temp_wt))
        return patch

    def request(self, patch, integration=None):
        digest = hashlib.sha256(patch).hexdigest()
        value = integration or {
            "ids": ["a" * 32],
            "base": self.base,
            "sha256": digest,
        }
        return {
            "cwd": str(self.repo),
            "task": "verify merged patch",
            "isolate": True,
            "verify": [sys.executable, "-c", "pass"],
            "verify_timeout": 5,
            "max_repairs": 1,
            "model": "pro",
            "_integration": value,
            "_review_patch": base64.b64encode(patch).decode(),
        }

    def meta(self, job_id):
        return json.loads((self.root / job_id / "meta").read_text())

    def test_integration_delegate_applies_patch_and_records_meta(self):
        patch = self.patch_bytes()
        args = self.request(patch)
        got = worker.local_call("delegate", args)
        meta = self.meta(got["id"])
        self.assertEqual(meta["integration"], args["_integration"])
        self.assertNotIn("peer_review", meta)
        self.assertNotIn("peer_review", got)
        self.assertNotIn("_review_patch", meta)
        self.assertNotIn("_integration", meta)
        self.assertEqual(got["integration"], args["_integration"])
        self.assertEqual(got["model"], worker.MODELS["flash"])
        self.assertEqual(meta["model"], "flash")
        self.assertEqual(meta["verify"], args["verify"])
        self.assertEqual(meta["max_repairs"], 1)
        self.assertEqual(meta["base"], self.base)
        worktree = Path(meta["worktree"])
        self.assertEqual((worktree / "file.txt").read_text(), "changed\n")
        self.assertEqual(isolate.diff(worktree, self.base), patch)
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.launched[0].kwargs["cwd"], str(worktree))
        child_args = json.loads(self.launched[0].stdin.data)
        self.assertEqual(
            child_args[child_args.index("--model") + 1], worker.MODELS["flash"]
        )

    def test_integration_delegate_can_omit_task(self):
        patch = self.patch_bytes()
        args = self.request(patch)
        del args["task"]
        got = worker.local_call("delegate", args)
        self.assertEqual(self.meta(got["id"])["integration"], args["_integration"])
        self.assertEqual(len(self.launched), 1)

    def test_integration_delegate_rejects_baseline_mismatch(self):
        patch = self.patch_bytes()
        digest = hashlib.sha256(patch).hexdigest()
        args = self.request(
            patch,
            integration={"ids": ["a" * 32], "base": "0" * 40, "sha256": digest},
        )
        with self.assertRaisesRegex(ValueError, "baseline"):
            worker.local_call("delegate", args)
        self.assertEqual(self.launched, [])

    def test_integration_delegate_rejects_invalid_requests(self):
        patch = self.patch_bytes()
        bad = []
        args = self.request(patch)
        del args["isolate"]
        bad.append((args, "isolate"))
        args = self.request(patch)
        del args["verify"]
        bad.append((args, "verify"))
        args = self.request(patch)
        del args["_review_patch"]
        bad.append((args, "review patch"))
        args = self.request(patch, integration={"ids": [], "base": self.base, "sha256": "a" * 64})
        bad.append((args, "Invalid integration"))
        args = self.request(patch)
        args["session"] = "ses_old"
        bad.append((args, "fresh isolated"))
        for request, message in bad:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    worker.local_call("delegate", request)
        self.assertEqual(self.launched, [])


class RunIntegrationTest(GitTestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.base_dir / "repo"
        self.base = self.make_repo(self.repo)
        self.folder = self.base_dir / "job"
        self.folder.mkdir()
        self.worktree = self.base_dir / "worktree"
        isolate.create(self.repo, self.worktree)
        (self.worktree / "file.txt").write_text("change\n")
        self.patch = isolate.diff(self.worktree, self.base)
        self.digest = hashlib.sha256(self.patch).hexdigest()

    def meta(self, verify, **extra):
        meta = {
            "cwd": str(self.repo),
            "worktree": str(self.worktree),
            "base": self.base,
            "model": "flash",
            "backend": "cli",
            "verify": verify,
            "verify_timeout": 10,
            "max_repairs": 0,
            "archive_owned": False,
            "integration": {
                "ids": ["a" * 32],
                "base": self.base,
                "sha256": self.digest,
            },
            **extra,
        }
        (self.folder / "meta").write_text(json.dumps(meta))
        (self.folder / "events").write_text("")
        return meta

    def run_job(self, meta, execute=None, summaries=None):
        (self.folder / "meta").write_text(json.dumps(meta))
        (self.folder / "events").write_text("")
        execute_mock = Mock(side_effect=execute) if execute else Mock(return_value=0)
        with patch.object(worker.sys, "stdin", io.StringIO("[]")), patch.object(
            worker, "execute", execute_mock
        ):
            if summaries is not None:
                with patch.object(worker, "summarize", side_effect=summaries):
                    worker.run(self.folder)
            else:
                worker.run(self.folder)
        result = json.loads((self.folder / "result").read_text())
        return result, execute_mock

    def test_verify_passes_without_calling_model(self):
        meta = self.meta([sys.executable, "-c", "pass"])
        result, execute = self.run_job(meta)
        self.assertFalse(execute.called)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["verification"]["status"], "passed")
        self.assertEqual(result["verified_sha256"], self.digest)
        self.assertNotIn("model_status", result)
        self.assertNotIn("session", result)
        self.assertEqual(
            json.loads((self.folder / "execution").read_text()), result
        )

    def test_default_failure_does_not_call_model(self):
        meta = self.meta([sys.executable, "-c", "raise SystemExit(5)"])
        result, execute = self.run_job(meta)
        self.assertFalse(execute.called)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Verification failed")
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertEqual(result["verification"]["exit"], 5)
        self.assertNotIn("verified_sha256", result)
        self.assertEqual(result["repairs"], 0)

    def test_verification_modifying_patch_cannot_pass(self):
        code = (
            "import pathlib; "
            "pathlib.Path('file.txt').write_text('mutated\\n')"
        )
        meta = self.meta(
            [sys.executable, "-c", code], max_repairs=2
        )
        result, execute = self.run_job(meta)
        self.assertFalse(execute.called)
        self.assertEqual(result["status"], "failed")
        self.assertIn("changed during verification", result["error"])
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertIsNone(result["verification"]["exit"])
        self.assertNotIn("verified_sha256", result)
        self.assertEqual(result["repairs"], 0)

    def test_changed_baseline_patch_fails_before_verify(self):
        marker = self.folder / "ran"
        code = (
            "import pathlib, sys; "
            "pathlib.Path(sys.argv[1]).write_text('ran')"
        )
        meta = self.meta(
            [sys.executable, "-c", code, str(marker)], max_repairs=2
        )
        meta["integration"]["sha256"] = "f" * 64
        result, execute = self.run_job(meta)
        self.assertFalse(execute.called)
        self.assertFalse(marker.exists())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Integration patch changed")
        self.assertNotIn("verified_sha256", result)

    def test_explicit_repairs_start_fresh_flash_and_reverify(self):
        code = (
            "import pathlib, sys; "
            "sys.exit(0 if pathlib.Path('file.txt').read_text() == 'fixed\\n' else 3)"
        )
        meta = self.meta(
            [sys.executable, "-c", code], max_repairs=1, model="pro"
        )
        calls = []

        def fake_execute(args, folder):
            calls.append(args)
            (self.worktree / "file.txt").write_text("fixed\n")
            return 0

        result, execute = self.run_job(
            meta,
            execute=fake_execute,
            summaries=[summary(session="ses_new", tokens=5, text="fixed", tools=2)],
        )
        self.assertEqual(len(calls), 1)
        command = calls[0]
        self.assertEqual(command[command.index("--model") + 1], worker.MODELS["flash"])
        self.assertNotIn("--session", command)
        self.assertIn("退出码 3", command[-1])
        self.assertEqual((self.worktree / "file.txt").read_text(), "fixed\n")
        new_digest = hashlib.sha256(isolate.diff(self.worktree, self.base)).hexdigest()
        self.assertNotEqual(new_digest, self.digest)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["verified_sha256"], new_digest)
        self.assertEqual(result["verification"]["status"], "passed")
        self.assertEqual(result["repairs"], 1)
        self.assertEqual(result["session"], "ses_new")
        self.assertEqual(result["model"], "flash")
        self.assertEqual(result["model_status"], "completed")
        self.assertEqual(result["tokens"]["input"], 5)
        self.assertEqual(result["tools"], 2)
        self.assertEqual(result["text"], "fixed")
        self.assertTrue((self.folder / "events.0").exists())

    def test_repair_rounds_resume_new_session_and_stop_at_limit(self):
        meta = self.meta(
            [sys.executable, "-c", "raise SystemExit(2)"], max_repairs=2
        )
        calls = []

        def fake_execute(args, folder):
            calls.append(args)
            return 0

        result, execute = self.run_job(
            meta,
            execute=fake_execute,
            summaries=[
                summary(session="ses_new1", tokens=1),
                summary(session="ses_new2", tokens=2),
            ],
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("--model") + 1], worker.MODELS["flash"])
        self.assertNotIn("--session", calls[0])
        self.assertEqual(calls[1][calls[1].index("--model") + 1], worker.MODELS["flash"])
        self.assertEqual(
            calls[1][calls[1].index("--session") + 1], "ses_new1"
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertEqual(result["repairs"], 2)
        self.assertEqual(result["tokens"]["input"], 3)
        self.assertEqual(result["session"], "ses_new2")
        self.assertNotIn("verified_sha256", result)

    def test_timeout_and_start_error_do_not_repair(self):
        meta = self.meta(
            ["no-such-command-for-integration"],
            max_repairs=2,
        )
        result, execute = self.run_job(meta)
        self.assertFalse(execute.called)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["verification"]["exit"])
        self.assertEqual(result["repairs"], 0)
        self.assertNotIn("verified_sha256", result)


if __name__ == "__main__":
    unittest.main()
