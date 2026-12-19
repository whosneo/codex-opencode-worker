import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import lifecycle
import verify
import worker


def wait_for(path, timeout=5):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        if path.exists():
            return True
        time.sleep(0.02)
    return False


class VerifyValidationTest(unittest.TestCase):
    def test_command_and_timeout_validation(self):
        self.assertEqual(verify.command(["python3", "-c", "pass"]), ["python3", "-c", "pass"])
        for bad in (
            None,
            [],
            "python3 -c pass",
            [""],
            ["python3", 3],
            ["python3", "x" * 5000],
            ["python3", "a\0b"],
            ["python3"] * 65,
        ):
            with self.assertRaises(ValueError):
                verify.command(bad)
        self.assertEqual(verify.timeout(None), verify.DEFAULT_TIMEOUT)
        self.assertEqual(verify.timeout(0.5), 0.5)
        for bad in (True, False, 0, -1, 601, float("inf"), "10", []):
            with self.assertRaises(ValueError):
                verify.timeout(bad)


class VerifyRunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.folder = self.base / "job"
        self.cwd = self.base / "project"
        self.folder.mkdir()
        self.cwd.mkdir()

    def test_success_uses_project_cwd_and_discards_output(self):
        code = (
            "import pathlib; pathlib.Path('made.txt').write_text('ok'); "
            "print('x' * 5000)"
        )
        ev = verify.run([sys.executable, "-c", code], self.cwd, self.folder, 10)
        self.assertEqual(ev["status"], "passed")
        self.assertEqual(ev["exit"], 0)
        self.assertNotIn("output", ev)
        self.assertEqual((self.cwd / "made.txt").read_text(), "ok")
        self.assertFalse((self.folder / "made.txt").exists())

    def test_failure_and_start_error_are_not_passed(self):
        code = "import sys; print('bad output'); sys.exit(7)"
        ev = verify.run([sys.executable, "-c", code], self.cwd, self.folder, 10)
        self.assertEqual((ev["status"], ev["exit"]), ("failed", 7))
        self.assertNotIn("bad output", json.dumps(ev))
        ev = verify.run(["no-such-command-for-test"], self.cwd, self.folder, 10)
        self.assertEqual(ev["status"], "failed")
        self.assertIsNone(ev["exit"])
        self.assertEqual(ev["error"], "Verification command failed to start")

    def test_cancel_before_and_during_execution(self):
        marker = self.folder / "ran"
        code = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('ran')"
        (self.folder / "cancel").touch()
        ev = verify.run(
            [sys.executable, "-c", code, str(marker)], self.cwd, self.folder, 10
        )
        self.assertEqual(ev["status"], "cancelled")
        self.assertFalse(marker.exists())
        (self.folder / "cancel").unlink()

        ready = self.folder / "ready"
        code = (
            "import pathlib, sys, time; "
            "pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(30)"
        )
        result = {}
        with patch.object(lifecycle, "GRACE", 0.2):
            thread = threading.Thread(
                target=lambda: result.setdefault(
                    "ev",
                    verify.run(
                        [sys.executable, "-c", code, str(ready)],
                        self.cwd,
                        self.folder,
                        20,
                    ),
                ),
                daemon=True,
            )
            thread.start()
            self.assertTrue(wait_for(ready))
            (self.folder / "cancel").touch()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["ev"]["status"], "cancelled")
        self.assertIsNone(result["ev"]["exit"])

    def test_timeout_stops_process_group(self):
        pidfile = self.folder / "child.pid"
        code = (
            "import pathlib, subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(30)"
        )
        start = time.monotonic()
        with patch.object(lifecycle, "GRACE", 0.2):
            ev = verify.run(
                [sys.executable, "-c", code, str(pidfile)],
                self.cwd,
                self.folder,
                1,
            )
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(ev["status"], "timeout")
        self.assertIsNone(ev["exit"])
        self.assertTrue(wait_for(pidfile))
        pid = int(pidfile.read_text())
        limit = time.monotonic() + 2
        alive = True
        while time.monotonic() < limit:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive)


class WorkerVerifyTest(unittest.TestCase):
    secret = "SECRET_REASONING_EVENT"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        base = Path(tmp.name)
        self.folder = base / "job"
        self.folder.mkdir()
        self.project = base / "project"
        self.project.mkdir()
        events = [
            {"type": "text", "sessionID": "ses_v", "part": {"text": "model done"}},
            {
                "type": "reasoning",
                "sessionID": "ses_v",
                "part": {"text": self.secret},
            },
            {
                "type": "step_finish",
                "sessionID": "ses_v",
                "part": {"reason": "stop", "tokens": {"input": 1, "output": 2}},
            },
        ]
        (self.folder / "events").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n"
        )

    def run_job(self, verify_args, timeout=10, rc=0, patch_stdin=True):
        meta = {
            "cwd": str(self.project),
            "model": "flash",
            "verify": verify_args,
            "verify_timeout": timeout,
            "archive_owned": False,
            "session": "ses_v",
        }
        (self.folder / "meta").write_text(json.dumps(meta))
        with patch.object(worker.sys, "stdin", io.StringIO("[]")), patch.object(
            worker, "execute", return_value=rc
        ):
            worker.run(self.folder)
        return json.loads((self.folder / "result").read_text())

    def test_passed_failure_timeout_and_skipped(self):
        code = "import sys; print(sys.argv[1]); sys.exit(int(sys.argv[2]))"
        result = self.run_job(
            [sys.executable, "-c", code, "verify-ok", "0"], timeout=10
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["model_status"], "completed")
        self.assertEqual(result["verification"]["status"], "passed")
        self.assertEqual(result["verification"]["exit"], 0)
        self.assertNotIn("verify-ok", json.dumps(result["verification"]))
        persisted = json.loads((self.folder / "verification").read_text())
        self.assertEqual(persisted, result["verification"])
        rendered = json.dumps(result)
        self.assertNotIn(self.secret, rendered)
        self.assertNotIn(self.secret, (self.folder / "verification").read_text())

        result = self.run_job(
            [sys.executable, "-c", code, "verify-bad", "4"], timeout=10
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["model_status"], "completed")
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertEqual(result["verification"]["exit"], 4)
        self.assertEqual(result["error"], "Verification failed")

        sleep = [sys.executable, "-c", "import time; time.sleep(30)"]
        with patch.object(lifecycle, "GRACE", 0.2):
            result = self.run_job(sleep, timeout=0.5)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["model_status"], "completed")
        self.assertEqual(result["verification"]["status"], "timeout")
        self.assertIsNone(result["exit"])

        result = self.run_job(
            [sys.executable, "-c", "pass"], timeout=10, rc="cancelled"
        )
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["model_status"], "cancelled")
        self.assertEqual(result["verification"]["status"], "skipped")
        self.assertNotEqual(result["verification"]["status"], "passed")

    def test_cancel_during_verification(self):
        ready = self.folder / "ready"
        code = (
            "import pathlib, sys, time; "
            "pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(30)"
        )
        (self.folder / "meta").write_text(
            json.dumps(
                {
                    "cwd": str(self.project),
                    "model": "flash",
                    "verify": [sys.executable, "-c", code, str(ready)],
                    "verify_timeout": 30,
                    "archive_owned": False,
                }
            )
        )
        result = {}
        with patch.object(lifecycle, "GRACE", 0.2), patch.object(
            worker.sys, "stdin", io.StringIO("[]")
        ), patch.object(worker, "execute", return_value=0):
            thread = threading.Thread(
                target=lambda: result.setdefault("done", worker.run(self.folder)),
                daemon=True,
            )
            thread.start()
            self.assertTrue(wait_for(ready))
            (self.folder / "cancel").touch()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        report = json.loads((self.folder / "result").read_text())
        self.assertEqual(report["status"], "cancelled")
        self.assertEqual(report["model_status"], "completed")
        self.assertEqual(report["verification"]["status"], "cancelled")

    def test_old_flow_without_verify_unchanged(self):
        (self.folder / "meta").write_text(
            json.dumps(
                {
                    "cwd": str(self.project),
                    "model": "flash",
                    "archive_owned": False,
                }
            )
        )
        with patch.object(worker.sys, "stdin", io.StringIO("[]")), patch.object(
            worker, "execute", return_value=0
        ):
            worker.run(self.folder)
        result = json.loads((self.folder / "result").read_text())
        self.assertEqual(result["status"], "completed")
        self.assertNotIn("verification", result)
        self.assertFalse((self.folder / "verification").exists())


if __name__ == "__main__":
    unittest.main()
