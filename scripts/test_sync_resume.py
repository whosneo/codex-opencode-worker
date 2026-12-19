import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import control
import sync_jobs as sync


class ResumeTests(unittest.TestCase):
    def test_resume_same_host_clean_base(self):
        old, new = "a" * 32, "b" * 32
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            sync, "RECEIPTS", Path(tmp)
        ), patch.object(sync.remote, "hosts", return_value=["one", "two"]), patch.object(
            sync.remote, "forward", return_value={"id": new}
        ) as send, patch.object(sync.merge, "_root"), patch.object(
            sync.merge, "_check_head"
        ) as check, patch.object(sync.merge, "_git", return_value=b"") as status:
            cwd = str(Path(tmp).resolve())
            record = dict(host="one", cwd=cwd, base="123")
            sync.receipt(old).write_text(json.dumps(record))
            task = dict(sync=True, resume=old, host="one", task="fix", cwd=cwd)
            for bad in (dict(host="two"), dict(cwd="/"), dict(sync=False),
                        dict(session="test"), dict(_resume_job=old), dict(_review_patch="x")):
                with self.assertRaises(ValueError):
                    control.rpc("delegate", dict(task, **bad), None)
            status.return_value = b" M file"
            with self.assertRaises(ValueError):
                control.rpc("delegate", task, None)
            send.assert_not_called()
            status.return_value = b""
            result = control.rpc("delegate", task, None)
            check.assert_called()
            send.assert_called_once_with("one", "_sync", {"resume": old, "task": {"task": "fix"}})
            self.assertEqual(result["pack_bytes"], 0)
            self.assertEqual(json.loads(sync.receipt(new).read_text()), record)

    def test_successor_invalidates_previous_export(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp).resolve()):
            root = Path.home() / ".local/state/opencode-worker-v2"
            old = root / ("a" * 32)
            repo = root / "sources/snapshot-test"
            repo.mkdir(parents=True)
            old.mkdir()
            (old / "meta").write_text(json.dumps({"cwd": str(repo)}))
            args = {"resume": old.name, "task": {"task": "fix"}}
            local = Mock(return_value={"id": "b" * 32})
            sync.start(args, local)
            local.assert_called_once_with("delegate", dict(task="fix", isolate=False,
                                                         cwd=str(repo), _resume_job=old.name))
            with self.assertRaisesRegex(ValueError, "successor"):
                sync.export(old)
            with self.assertRaisesRegex(ValueError, "successor"):
                sync.start(args, local)
            local.assert_called_once()

    def test_review_never_applies(self):
        for args in ({"reviewer": "local"}, {"review_sha256": "x"},
                     {"reviewer": "local", "review_sha256": "x", "apply_sha256": "x"}):
            with self.assertRaises(ValueError):
                control.rpc("gather", dict(args, ids=["a" * 32]), None)

    def test_peer_copy_cannot_apply_to_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "meta").write_text(json.dumps({"peer_review": True}))
            with self.assertRaisesRegex(ValueError, "cannot be applied"):
                control.review(folder, {"apply_sha256": "a" * 64})

    def test_mcp_schema(self):
        import worker

        tools = {name: props for name, _, props, _ in worker.TOOLS}
        for key in ("reviewer", "review_sha256", "mode", "files", "hunks", "cache_sha256"):
            self.assertIn(key, tools["gather"])
        for key in ("max_repairs", "resume"):
            self.assertIn(key, tools["delegate"])
        self.assertIn("max_repairs", tools["parallel"]["tasks"]["items"]["properties"])
