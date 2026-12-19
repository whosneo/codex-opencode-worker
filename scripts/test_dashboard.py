import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import control
import remote
import sync_jobs
import worker


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.receipts = self.root / "receipts"
        self.receipts.mkdir()
        self.job = "a" * 32
        config = patch.object(sync_jobs, "RECEIPTS", self.receipts)
        config.start()
        self.addCleanup(config.stop)

    def test_all_maps_project_and_keeps_partial_results(self):
        project = str(self.root / "project")
        for job, host in ((self.job, "one"), ("b" * 32, "two")):
            (self.receipts / job).write_text(json.dumps(dict(cwd=project, host=host)))
        (self.receipts / ("e" * 32)).write_text("bad")
        local = Mock(return_value={"jobs": []})
        requests = {}

        def send(host, name, args):
            requests[host] = args
            if host == "two":
                raise ValueError("private failure")
            return {"jobs": [{"id": self.job}]}

        with patch.object(remote, "hosts", return_value=["one", "two"]), patch.object(
            remote, "forward", side_effect=send
        ):
            result = control.rpc("jobs", dict(host="all", project=project, limit=2), local)
        local.assert_called_once_with("jobs", dict(cwd=project, limit=2))
        self.assertEqual(requests["one"], dict(_project_ids=[self.job], limit=2))
        self.assertIn("error", result["hosts"]["two"])
        self.assertNotIn("private failure", str(result))
        self.assertEqual(result["hosts"]["one"]["jobs"][0], dict(
            host="one", id=self.job, project=project, sync=True
        ))

    def test_metrics_cover_registered_tools(self):
        import metrics
        self.assertEqual({t[0] for t in worker.TOOLS}, metrics.TOOLS)

    def test_reject_ambiguous_or_external_internal_filters(self):
        for args in ({"project": "relative"}, {"host": "all", "cwd": "/"},
                     {"project": "/", "cwd": "/"}, {"_project_ids": []}):
            with self.assertRaises(ValueError):
                control.rpc("jobs", args, None)

    def test_local_successor_rejects_duplicate_and_old_review(self):
        folder = self.root / self.job
        folder.mkdir()
        (folder / "meta").write_text(json.dumps({"cwd": str(self.root)}))
        local = Mock(return_value={"id": "c" * 32})
        args = dict(cwd=str(self.root), task="continue", resume=self.job)
        result = control.rpc("delegate", args, local)
        self.assertEqual(result["host"], "local")
        with self.assertRaises(ValueError):
            control.rpc("delegate", args, local)
        with self.assertRaises(ValueError):
            control.review(folder, {})
        local.assert_called_once()

    def test_mcp_counts_exact_wire_bytes_including_errors(self):
        requests = [dict(id=i, method="tools/call", params={"name": "review"}) for i in range(2)]
        data = io.StringIO("".join(json.dumps(r) + "\n" for r in requests))
        out = io.StringIO()
        with patch.object(worker.sys, "stdin", data), patch.object(worker.sys, "stdout", out), patch.object(
            worker, "call", side_effect=[{"diff": "示例"}, ValueError("private")]
        ), patch("metrics.record", side_effect=OSError) as write:
            worker.serve()
        lines = out.getvalue().splitlines(keepends=True)
        self.assertEqual(len(lines), 2)
        self.assertEqual(write.call_count, 2)
        for i, call in enumerate(write.call_args_list):
            self.assertEqual(call.args[-1], len(lines[i].encode()))
            self.assertEqual(call.kwargs["error"], bool(i))
        self.assertIsNone(write.call_args_list[-1].args[2])
