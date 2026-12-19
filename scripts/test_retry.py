import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import worker


class CaptureStdin(io.BytesIO):
    def __exit__(self, *exc):
        self.data = self.getvalue()
        self.close()


class TestRetry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(patch.stopall)
        base = Path(temp.name)
        self.root = base / "jobs"
        self.proj = (base / "project").resolve()
        self.other = (base / "other").resolve()
        for path in (self.root, self.proj, self.other):
            path.mkdir()
        patch.object(worker, "ROOT", self.root).start()
        self.launched = []
        patch.object(worker.subprocess, "Popen", side_effect=self.fake_popen).start()

    def fake_popen(self, cmd, **kwargs):
        proc = Mock(cmd=cmd, kwargs=kwargs, stdin=CaptureStdin())
        self.launched.append(proc)
        return proc

    def add_job(self, cwd, status="failed", model="flash", failures=0):
        job = self.root / uuid.uuid4().hex
        job.mkdir()
        meta = {"cwd": str(cwd), "model": model, "failures": failures}
        (job / "meta").write_text(json.dumps(meta), encoding="utf-8")
        (job / "result").write_text(json.dumps({"status": status}), encoding="utf-8")
        return job.name

    def delegate(self, cwd, **extra):
        return worker.call("delegate", {"cwd": str(cwd), "task": "fix typo", **extra})

    def job_meta(self, job_id):
        meta = json.loads((self.root / job_id / "meta").read_text())
        return meta["model"], meta["failures"]

    def model_arg(self):
        args = json.loads(self.launched[-1].stdin.data)
        return args[args.index("--model") + 1]

    def test_retry_stays_flash_after_failures(self):
        got = self.delegate(self.proj, retry=self.add_job(self.proj))
        self.assertEqual(got["model"], worker.MODELS["flash"])
        self.assertEqual(self.job_meta(got["id"]), ("flash", 1))
        (self.root / got["id"] / "result").write_text('{"status": "failed"}')
        got = self.delegate(self.proj, retry=got["id"])
        self.assertEqual(got["model"], worker.MODELS["flash"])
        self.assertEqual(self.model_arg(), worker.MODELS["flash"])
        self.assertEqual(self.job_meta(got["id"]), ("flash", 2))

    def test_retry_does_not_promote_prior_pro(self):
        prior = self.add_job(self.proj, model="pro", failures=2)
        got = self.delegate(self.proj, retry=prior, task="hard debugging")
        self.assertEqual(got["model"], worker.MODELS["flash"])
        self.assertEqual(self.model_arg(), worker.MODELS["flash"])

    def test_explicit_model_override_on_retry(self):
        prior = self.add_job(self.proj, model="pro", failures=2)
        got = self.delegate(self.proj, model="pro", retry=prior, task="fix typo")
        self.assertEqual(got["model"], worker.MODELS["pro"])
        self.assertEqual(self.model_arg(), worker.MODELS["pro"])
        self.assertEqual(self.job_meta(got["id"]), ("pro", 3))
        got = self.delegate(
            self.proj, model="flash", retry=prior, task="hard debugging"
        )
        self.assertEqual(got["model"], worker.MODELS["flash"])
        self.assertEqual(self.model_arg(), worker.MODELS["flash"])

    def test_retry_rejected_across_projects(self):
        prior = self.add_job(self.proj)
        with self.assertRaisesRegex(ValueError, "Retry requires"):
            self.delegate(self.other, retry=prior)
        self.assertEqual(self.launched, [])

    def test_unknown_model_rejected(self):
        with self.assertRaisesRegex(ValueError, "model must be"):
            self.delegate(self.proj, model="unknown")
        self.assertEqual(self.launched, [])


if __name__ == "__main__":
    unittest.main()
