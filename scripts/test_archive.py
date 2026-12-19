import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import archive


class ArchiveTest(unittest.TestCase):
    def test_success_calls_node_script(self):
        completed = subprocess.CompletedProcess([], 0, '{"status":"success"}', "")
        with (
            patch.object(archive, "_command", return_value=["node", "archive.mjs", "ses_1", "true"]),
            patch.object(archive.subprocess, "run", return_value=completed) as run,
        ):
            self.assertEqual(
                archive.set_archived("ses_1", True), {"status": "success"}
            )
        run.assert_called_once_with(
            ["node", "archive.mjs", "ses_1", "true"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_command_uses_configured_node_and_script(self):
        script = Path(archive.__file__).resolve().with_name("archive.mjs")
        with (
            patch.dict(archive.os.environ, {"OPENCODE_WORKER_NODE": "/opt/node"}),
            patch.object(Path, "is_dir", return_value=True),
        ):
            self.assertEqual(
                archive._command("ses_1", False),
                ["/opt/node", str(script), "ses_1", "false"],
            )

    def test_failure_does_not_leak_auth(self):
        secret = "Basic dXNlcjpwYXNz"
        completed = subprocess.CompletedProcess(
            [], 1, '{"status":"error","error":"' + secret + '"}', "Authorization: " + secret
        )
        with (
            patch.object(archive, "_command", return_value=["node", "archive.mjs"]),
            patch.object(archive.subprocess, "run", return_value=completed),
        ):
            result = archive.set_archived("ses_1", True)
        self.assertEqual(result["status"], "error")
        self.assertNotIn(secret, str(result))
        self.assertNotIn("Authorization", str(result))

    def test_timeout_and_invalid_arguments(self):
        with (
            patch.object(archive, "_command", return_value=["node", "archive.mjs"]),
            patch.object(
                archive.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["node"], 10),
            ),
        ):
            self.assertEqual(archive.set_archived("ses_1", True)["status"], "error")
        self.assertEqual(archive.set_archived("", True)["status"], "error")
        self.assertEqual(archive.set_archived("ses_1", "true")["status"], "error")


if __name__ == "__main__":
    unittest.main()
