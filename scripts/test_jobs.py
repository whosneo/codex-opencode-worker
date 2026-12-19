import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import worker


class JobTest(unittest.TestCase):
    def test_delegate_cancel_usage(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "cli"
            fake.write_text("#!/bin/sh\nexec sleep 15\n")
            fake.chmod(0o700)
            with (
                patch.object(worker, "ROOT", Path(d) / "state"),
                patch.object(worker, "BIN", str(fake)),
            ):
                job = worker.call("delegate", {"cwd": d, "task": "debug deadlock"})
                self.assertEqual(job["model"], worker.MODELS["flash"])
                ref = {"id": job["id"]}
                self.assertEqual(
                    worker.call("result", dict(ref, wait=1))["status"], "running"
                )
                worker.call("cancel", ref)
                self.assertEqual(
                    worker.call("result", dict(ref, wait=7))["status"], "cancelled"
                )
                self.assertEqual(
                    worker.call("usage", {"cwd": d})["flash"]["statuses"],
                    {"cancelled": 1},
                )
