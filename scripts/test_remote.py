import json
import subprocess
import unittest
from unittest import mock

import remote


class HostsTest(unittest.TestCase):
    def test_parse(self):
        with mock.patch.dict(
            "os.environ", {"OPENCODE_WORKER_HOSTS": " a , b-1,c_2 ,,a "}
        ):
            self.assertEqual(remote.hosts(), ["a", "b-1", "c_2"])

    def test_empty(self):
        with mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": ""}):
            self.assertEqual(remote.hosts(), [])
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(remote.hosts(), [])

    def test_rejects_unsafe(self):
        for bad in [
            "local",
            "LOCAL",
            "-a",
            "_a",
            "a b",
            "a;b",
            "a.b",
            "a@b",
            "-oProxy",
        ]:
            with mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "ok," + bad}):
                with self.assertRaises(ValueError):
                    remote.hosts()


class ForwardTest(unittest.TestCase):
    def call(self, host, name, args, stdout, returncode=0, env="box"):
        proc = subprocess.CompletedProcess([], returncode, stdout, "secret-stderr")
        with (
            mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": env}),
            mock.patch.object(remote.subprocess, "run", return_value=proc) as run,
        ):
            result = remote.forward(host, name, args)
        return result, run

    def test_success(self):
        result, run = self.call("box", "models", {}, '{"data": {"flash": {}}}')
        self.assertEqual(result, {"flash": {}})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("BatchMode=yes", cmd)
        self.assertTrue(any(c.startswith("ConnectTimeout=") for c in cmd))
        self.assertEqual(cmd[-2], "box")
        self.assertIn(
            "python3 -B ~/Projects/codex-opencode-worker/scripts/worker.py --rpc", cmd
        )
        kw = run.call_args.kwargs
        self.assertEqual(json.loads(kw["input"]), {"name": "models", "args": {}})
        self.assertEqual(kw["timeout"], 50)
        self.assertEqual(kw["stderr"], subprocess.DEVNULL)

    def test_error(self):
        proc = subprocess.CompletedProcess([], 0, '{"error": "bad args"}', "secret")
        with (
            mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "box"}),
            mock.patch.object(remote.subprocess, "run", return_value=proc),
        ):
            with self.assertRaisesRegex(ValueError, "bad args") as ctx:
                remote.forward("box", "result", {"id": "x"})
        self.assertNotIn("secret", str(ctx.exception))

    def test_bad_responses(self):
        for out in [
            "",
            "nope",
            "[]",
            '{"x": 1}',
            '{"data": 1, "error": "x"}',
            '{"error": 3}',
        ]:
            proc = subprocess.CompletedProcess([], 0, out, "")
            with (
                mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "box"}),
                mock.patch.object(remote.subprocess, "run", return_value=proc),
            ):
                with self.assertRaises(ValueError):
                    remote.forward("box", "models", {})

    def test_nonzero_hides_stderr(self):
        proc = subprocess.CompletedProcess([], 255, "", "secret-stderr")
        with (
            mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "box"}),
            mock.patch.object(remote.subprocess, "run", return_value=proc),
        ):
            with self.assertRaises(ValueError) as ctx:
                remote.forward("box", "models", {})
        self.assertNotIn("secret", str(ctx.exception))

    def test_timeout(self):
        with (
            mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "box"}),
            mock.patch.object(
                remote.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("ssh", 50),
            ),
        ):
            with self.assertRaises(ValueError):
                remote.forward("box", "models", {})

    def test_host_checked_each_call(self):
        with mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "box"}):
            with mock.patch.object(remote.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    remote.forward("other", "models", {})
                run.assert_not_called()
        proc = subprocess.CompletedProcess([], 0, '{"data": 1}', "")
        with (
            mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "box"}),
            mock.patch.object(remote.subprocess, "run", return_value=proc),
        ):
            self.assertEqual(remote.forward("box", "models", {}), 1)
        with (
            mock.patch.dict("os.environ", {"OPENCODE_WORKER_HOSTS": "other"}),
            mock.patch.object(remote.subprocess, "run") as run,
        ):
            with self.assertRaises(ValueError):
                remote.forward("box", "models", {})
            run.assert_not_called()

    def test_disallowed_option_injection(self):
        with mock.patch.dict(
            "os.environ", {"OPENCODE_WORKER_HOSTS": "-oProxyCommand=x"}
        ):
            with self.assertRaises(ValueError):
                remote.forward("-oProxyCommand=x", "models", {})


if __name__ == "__main__":
    unittest.main()
