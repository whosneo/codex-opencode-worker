import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import control
import sync_jobs as sync


class SyncTests(unittest.TestCase):
    def test_dispatch_and_collect(self):
        jobs = ["a" * 32, "b" * 32]
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            sync, "RECEIPTS", Path(tmp)
        ), patch.object(sync.remote, "hosts", return_value=["one", "two"]), patch.object(
            sync.transfer, "snapshot", return_value={"base": "abc", "tree": "abc", "pack": ""}
        ), patch.object(sync.remote, "forward") as send:
            send.side_effect = [{"id": job} for job in jobs]
            extras = {
                "delivery": True,
                "verify": ["echo", "ok"],
                "verify_timeout": 9,
            }
            tasks = [
                dict(host=h, cwd=tmp, sync=True, task="test", **extras)
                for h in ("one", "two")
            ]
            result = control.rpc("parallel", {"tasks": tasks}, None)
            self.assertEqual([r["host"] for r in result], ["one", "two"])
            for call in send.call_args_list:
                self.assertEqual(call.args[1], "_sync")
                forwarded = call.args[2]["task"]
                self.assertNotIn("cwd", forwarded)
                for key, value in extras.items():
                    self.assertEqual(forwarded[key], value)
            send.side_effect = None
            send.return_value = base64.b64encode(b"patch").decode()
            data = "字" * 2000
            with patch.object(sync.merge, "combine", return_value=data.encode()) as combine, patch.object(
                sync.merge, "apply"
            ) as apply:
                page = sync.gather(dict(ids=jobs))
                combine.assert_called_with(str(Path(tmp).resolve()), "abc", [b"patch"] * 2)
                tail = sync.gather(dict(ids=jobs, offset=page["next"]))
                self.assertEqual(page["diff"] + tail["diff"], data)
                apply.assert_not_called()
                combine.return_value = b"changed"
                with self.assertRaises(ValueError):
                    sync.gather(dict(ids=jobs, apply_sha256=page["sha256"]))
                apply.assert_not_called()

    def test_reject_internal_rpc_and_invalid_inputs(self):
        for name in ("_export", "_sync"):
            with self.assertRaises(ValueError):
                control.rpc(name, {}, None)
        with self.assertRaises(ValueError):
            sync.gather({"ids": ["../x"]})
        with patch.object(sync.remote, "hosts", return_value=[]), patch.object(
            sync.transfer, "snapshot"
        ) as snapshot:
            with self.assertRaises(ValueError):
                sync.submit("local", {})
            snapshot.assert_not_called()

    def test_fallback_only_before_dispatch(self):
        full = dict(base="head", tree="tree", pack="YWJj")
        delta = dict(full, previous="old")
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            sync, "RECEIPTS", Path(tmp)
        ), patch.object(sync.remote, "hosts", return_value=["one"]), patch.object(
            sync.transfer, "snapshot", side_effect=[delta, full, delta]
        ), patch.object(sync.remote, "forward") as send:
            send.side_effect = [{"cache_miss": True}, {"id": "c" * 32}, ValueError("SSH")]
            job = sync.submit("one", dict(cwd=tmp, task="test"))
            self.assertEqual((job["sync_mode"], job["pack_bytes"]), ("fallback", 6))
            with self.assertRaisesRegex(ValueError, "SSH"):
                sync.submit("one", dict(cwd=tmp, task="test"))
            self.assertEqual(send.call_count, 3)
