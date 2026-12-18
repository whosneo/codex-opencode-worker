import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import lifecycle


class ExecuteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_success(self):
        code = (
            "import sys; print('out', flush=True); "
            "print('err', file=sys.stderr, flush=True)"
        )
        rc = lifecycle.execute([sys.executable, "-c", code], self.folder, timeout=10)
        self.assertEqual(rc, 0)
        events = (self.folder / "events").read_text()
        self.assertIn("out", events)
        self.assertIn("err", events)

    def test_cancel_before_launch(self):
        (self.folder / "cancel").touch()
        self.assertEqual(
            lifecycle.execute(["not-a-real-command"], self.folder), "cancelled"
        )
        self.assertEqual((self.folder / "events").read_text(), "")

    def test_cancel(self):
        events = self.folder / "events"
        code = "import time; print('ready', flush=True); time.sleep(30)"
        result = {}
        worker = threading.Thread(
            target=lambda: result.setdefault(
                "rc",
                lifecycle.execute(
                    [sys.executable, "-c", code], self.folder, timeout=15
                ),
            ),
            daemon=True,
        )
        worker.start()
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            if events.exists() and "ready" in events.read_text():
                break
            time.sleep(0.02)
        self.assertIn("ready", events.read_text())
        (self.folder / "cancel").touch()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result.get("rc"), "cancelled")

    def test_timeout(self):
        code = (
            "import signal, time; "
            "signal.signal(signal.SIGINT, signal.SIG_IGN); "
            "time.sleep(30)"
        )
        start = time.monotonic()
        with mock.patch.object(lifecycle, "GRACE", 0.2):
            rc = lifecycle.execute(
                [sys.executable, "-c", code], self.folder, timeout=0.3
            )
        elapsed = time.monotonic() - start
        self.assertEqual(rc, "timeout")
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 5)


if __name__ == "__main__":
    unittest.main()
