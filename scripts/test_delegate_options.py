import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import control
import worker


class CaptureStdin(io.BytesIO):
    def __exit__(self, *exc):
        self.data = self.getvalue()
        self.close()


class DelegateOptionsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(patch.stopall)
        base = Path(temp.name)
        self.root = base / "jobs"
        self.proj = (base / "project").resolve()
        for path in (self.root, self.proj):
            path.mkdir()
        patch.object(worker, "ROOT", self.root).start()
        self.launched = []
        patch.object(
            worker.subprocess, "Popen", side_effect=self.fake_popen
        ).start()

    def fake_popen(self, cmd, **kwargs):
        proc = Mock(cmd=cmd, kwargs=kwargs, stdin=CaptureStdin())
        self.launched.append(proc)
        return proc

    def delegate(self, **extra):
        return worker.call(
            "delegate", {"cwd": str(self.proj), "task": "fix typo", **extra}
        )

    def task_arg(self, index=-1):
        args = json.loads(self.launched[index].stdin.data)
        return args[-1]

    def meta(self, job_id):
        return json.loads((self.root / job_id / "meta").read_text())

    def test_delivery_template_only_when_requested(self):
        plain = self.delegate()
        self.assertEqual(self.task_arg(), "fix typo")
        self.assertNotIn("delivery", self.meta(plain["id"]))
        got = self.delegate(delivery=True)
        task = self.task_arg()
        self.assertTrue(task.endswith("fix typo"))
        for phrase in ("实现", "测试", "修复", "自审", "交付报告"):
            self.assertIn(phrase, task)
        self.assertIn("不要提交", task)
        self.assertIs(self.meta(got["id"])["delivery"], True)
        with self.assertRaisesRegex(ValueError, "delivery must be boolean"):
            self.delegate(delivery="yes")
        self.assertEqual(len(self.launched), 2)

    def test_verify_validation_and_metadata(self):
        got = self.delegate(
            verify=[worker.sys.executable, "-c", "pass"], verify_timeout=2.5
        )
        meta = self.meta(got["id"])
        self.assertEqual(meta["verify"], [worker.sys.executable, "-c", "pass"])
        self.assertEqual(meta["verify_timeout"], 2.5)
        got = self.delegate(verify=["echo", "ok"])
        self.assertEqual(self.meta(got["id"])["verify_timeout"], 120.0)

        invalid = [
            {"verify": []},
            {"verify": "echo ok"},
            {"verify": ["echo", 1]},
            {"verify": [""]},
            {"verify_timeout": 5},
            {"verify": ["echo"], "verify_timeout": 0},
            {"verify": ["echo"], "verify_timeout": 601},
            {"verify": ["echo"], "verify_timeout": True},
        ]
        for extra in invalid:
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError):
                    self.delegate(**extra)
        self.assertEqual(len(self.launched), 2)

    def test_parallel_preserves_delivery_and_verify(self):
        with patch.object(
            control, "checkout", return_value={"worktree": str(self.proj), "base": "abc"}
        ):
            got = worker.call(
                "parallel",
                {
                    "tasks": [
                        {
                            "cwd": str(self.proj),
                            "task": "one",
                            "delivery": True,
                            "verify": ["echo", "one"],
                            "verify_timeout": 3,
                        },
                        {
                            "cwd": str(self.proj),
                            "task": "two",
                            "verify": ["echo", "two"],
                        },
                    ]
                },
            )
        self.assertEqual(len(got), 2)
        self.assertEqual(len(self.launched), 2)
        for job in got:
            meta = self.meta(job["id"])
            self.assertIn("verify", meta)
            self.assertIs(job["model"], worker.MODELS["flash"])
            self.assertEqual(meta["worktree"], str(self.proj))
        tasks = [self.task_arg(index) for index in range(2)]
        delivered = [task for task in tasks if task.endswith("one")]
        plain = [task for task in tasks if task == "two"]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(len(plain), 1)
        for phrase in ("实现", "测试", "修复", "自审", "交付报告"):
            self.assertIn(phrase, delivered[0])
        self.assertIn("delivery", self.meta(got[0]["id"]))
        self.assertNotIn("delivery", self.meta(got[1]["id"]))

    def test_remote_delegate_and_parallel_forward_new_arguments(self):
        args = {
            "cwd": str(self.proj),
            "task": "remote task",
            "delivery": True,
            "verify": ["echo", "remote"],
            "verify_timeout": 4,
        }
        with patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "box"}), patch.object(
            control.remote, "forward", return_value={"id": "x", "model": "flash"}
        ) as forward:
            got = control.rpc("delegate", {**args, "host": "box"}, None)
            self.assertEqual(got["host"], "box")
            forward.assert_called_once_with("box", "delegate", args)
            forward.reset_mock()
            tasks = control.rpc(
                "parallel", {"tasks": [{**args, "host": "box"}]}, None
            )
            self.assertEqual(tasks[0]["host"], "box")
            called = forward.call_args
            self.assertEqual((called.args[0], called.args[1]), ("box", "delegate"))
            forwarded = called.args[2]
            for key in ("delivery", "verify", "verify_timeout"):
                self.assertEqual(forwarded[key], args[key])
            self.assertIs(forwarded["isolate"], True)


if __name__ == "__main__":
    unittest.main()
