import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import worker


class ArchiveFlowTest(unittest.TestCase):
    def test_ownership_requires_recorded_origin(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, "ROOT", Path(tmp)):
            folder = Path(tmp) / "job"
            folder.mkdir()
            (folder / "meta").write_text('{}')
            (folder / "result").write_text('{"session":"ses_test"}')
            self.assertFalse(worker.owns_session("ses_test"))
            self.assertTrue(worker.owns_session(None))
            (folder / "meta").write_text('{"archive_owned":true}')
            self.assertTrue(worker.owns_session("ses_test"))

    def test_completion_and_restore(self):
        for owned, status in [(True, "completed"), (False, "completed"), (True, "failed")]:
            with self.subTest(owned=owned, status=status), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp) / "job"
                folder.mkdir()
                (folder / "meta").write_text(json.dumps(dict(archive_owned=owned, session="ses_test")))
                (folder / "events").write_text("")
                report = dict(session="ses_test", finished=True, error=None)
                with patch.object(worker.sys, "stdin", io.StringIO('[]')), patch.object(
                    worker, "execute", return_value=0 if status=="completed" else 1
                ), patch.object(worker, "summarize", return_value=report), patch.object(
                    worker.archive, "set_archived", return_value={"status":"success"}
                ) as update:
                    worker.run(folder)
                result = json.loads((folder / "result").read_text())
                self.assertEqual(result["status"], status)
                self.assertEqual(update.call_count, (2 if status=="completed" else 1) if owned else 0)

    def test_archive_failure_preserves_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "job"
            folder.mkdir()
            (folder / "meta").write_text('{"archive_owned":true}')
            (folder / "events").write_text("")
            with patch.object(worker.sys, "stdin", io.StringIO('[]')), patch.object(
                worker, "execute", return_value=0
            ), patch.object(worker, "summarize", return_value=dict(session="ses_test",finished=True,error=None)), patch.object(
                worker.archive, "set_archived", return_value={"status":"error","error":"unavailable"}
            ):
                worker.run(folder)
            result=json.loads((folder/"result").read_text())
            self.assertEqual(result["status"],"completed")
            self.assertEqual(result["archive"]["status"], "error")
