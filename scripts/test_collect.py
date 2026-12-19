import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import collect
import control
import worker


def result(status="completed", **extra):
    return {"status": status, **extra}


class CollectValidationTest(unittest.TestCase):
    def test_rejects_invalid_inputs(self):
        query = lambda item, wait: result("running")
        for args in (
            {},
            {"jobs": []},
            {"jobs": [{"id": "a"}] * 17},
            {"jobs": "bad"},
            {"jobs": [None]},
            {"jobs": [{}]},
            {"jobs": [{"id": 1}]},
            {"jobs": [{"id": "a"}, {"id": "a"}]},
            {"jobs": [{"id": "a", "host": 1}]},
            {"jobs": [{"id": "a"}], "wait": -1},
            {"jobs": [{"id": "a"}], "wait": 26},
            {"jobs": [{"id": "a"}], "wait": True},
            {"jobs": [{"id": "a"}], "wait": "5"},
            {"jobs": [{"id": "a"}], "known": []},
            {"jobs": [{"id": "a"}], "known": {"a": 1}},
        ):
            with self.assertRaises(ValueError, msg=repr(args)):
                collect.run(args, query)
        with self.assertRaises(TypeError):
            collect.run({"jobs": [{"id": "a"}]}, None)


class CollectTest(unittest.TestCase):
    def test_compact_states_distinguish_completion_verification_and_review(self):
        records = {
            "run": result("running"),
            "done": result(
                "completed",
                model_status="completed",
                text="finished",
                tokens={"input": 3, "output": 4, "flag": True},
            ),
            "pass": result(
                "completed",
                model_status="completed",
                verification={"status": "passed", "exit": 0, "duration_ms": 5},
            ),
            "fail": result(
                "failed",
                model_status="completed",
                error="Verification failed",
                verification={
                    "status": "failed",
                    "exit": 2,
                    "output": "y" * 1000,
                },
                text="z" * 1000,
            ),
            "gone": result(
                "failed",
                model_status="failed",
                verification={"status": "skipped"},
            ),
            "slow": result(
                "timeout",
                model_status="completed",
                verification={"status": "timeout"},
            ),
            "stop": result(
                "cancelled",
                model_status="completed",
                verification={"status": "cancelled"},
            ),
        }
        got = collect.run(
            {"jobs": [{"id": k, "host": "box"} for k in records], "wait": 0},
            lambda item, wait: records[item["id"]],
        )
        out = {r["id"]: r for r in got["jobs"]}
        self.assertFalse(out["run"]["model_completed"])
        self.assertEqual(out["run"]["state"], "running")
        self.assertEqual(out["done"]["state"], "awaiting_review")
        self.assertTrue(out["done"]["model_completed"])
        self.assertIsNone(out["done"]["verified"])
        self.assertEqual(out["done"]["review"], "pending")
        self.assertEqual(out["done"]["tokens"], {"input": 3, "output": 4})
        self.assertEqual(out["pass"]["state"], "verification_passed")
        self.assertTrue(out["pass"]["verified"])
        self.assertEqual(out["pass"]["review"], "pending")
        self.assertEqual(out["fail"]["state"], "verification_failed")
        self.assertTrue(out["fail"]["model_completed"])
        self.assertFalse(out["fail"]["verified"])
        self.assertEqual(out["fail"]["review"], "pending")
        self.assertEqual(len(out["fail"]["summary"]), collect.SUMMARY_LIMIT)
        self.assertNotIn("output", out["fail"]["verification"])
        self.assertEqual(out["gone"]["state"], "failed")
        self.assertFalse(out["gone"]["verified"])
        self.assertEqual(out["slow"]["state"], "verification_timeout")
        self.assertFalse(out["slow"]["verified"])
        self.assertEqual(out["stop"]["state"], "verification_cancelled")
        self.assertFalse(out["stop"]["verified"])
        self.assertNotIn("flag", out["done"]["tokens"])

    def test_known_returns_only_changed_jobs(self):
        state = {
            "a": result("running"),
            "b": result(
                "completed",
                model_status="completed",
                text="one",
                verification={"status": "passed"},
            ),
        }

        def query(item, wait):
            return state[item["id"]]

        first = collect.run({"jobs": [{"id": "a"}, {"id": "b"}], "wait": 0}, query)
        self.assertEqual([r["id"] for r in first["jobs"]], ["a", "b"])
        self.assertEqual(set(first["states"]), {"a", "b"})

        second = collect.run(
            {"jobs": [{"id": "a"}, {"id": "b"}], "known": first["states"]},
            query,
        )
        self.assertEqual(second["jobs"], [])
        self.assertEqual(second["states"], first["states"])

        state["b"] = result(
            "failed",
            model_status="completed",
            text="two",
            verification={"status": "failed", "exit": 3},
        )
        third = collect.run(
            {"jobs": [{"id": "a"}, {"id": "b"}], "known": second["states"]},
            query,
        )
        self.assertEqual([r["id"] for r in third["jobs"]], ["b"])
        self.assertEqual(third["jobs"][0]["state"], "verification_failed")
        self.assertNotEqual(third["states"]["b"], second["states"]["b"])
        self.assertEqual(third["states"]["a"], second["states"]["a"])

        state["a"] = result(
            "completed", model_status="completed", text="now done"
        )
        fourth = collect.run(
            {"jobs": [{"id": "a"}, {"id": "b"}], "known": third["states"]},
            query,
        )
        self.assertEqual([r["id"] for r in fourth["jobs"]], ["a"])
        self.assertEqual(fourth["jobs"][0]["state"], "awaiting_review")

    def test_old_result_without_model_status_or_verification(self):
        got = collect.run(
            {"jobs": [{"id": "old"}], "wait": 0},
            lambda item, wait: {"status": "completed", "text": "legacy"},
        )
        record = got["jobs"][0]
        self.assertEqual(record["model_completed"], True)
        self.assertEqual(record["state"], "awaiting_review")
        self.assertIsNone(record["verified"])
        self.assertEqual(record["review"], "pending")

    def test_queries_run_concurrently_with_bounded_wait_and_isolate_errors(self):
        seen = []
        barrier = threading.Barrier(2)

        def query(item, wait):
            seen.append((item["id"], item["host"], wait))
            if item["id"] == "bad":
                raise ValueError("boom")
            barrier.wait(timeout=2)
            return result("running")

        start = time.monotonic()
        got = collect.run(
            {"jobs": [{"id": "bad"}, {"id": "x"}, {"id": "y"}], "wait": 7},
            query,
            default_host="box",
        )
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(
            [r["id"] for r in got["jobs"]], ["bad", "x", "y"]
        )
        self.assertEqual(got["jobs"][0]["state"], "error")
        self.assertEqual(got["jobs"][0]["error"], "boom")
        self.assertEqual(
            sorted(seen), [("bad", "box", 7), ("x", "box", 7), ("y", "box", 7)]
        )


class CollectControlTest(unittest.TestCase):
    def test_local_and_remote_jobs_and_default_host(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            worker, "ROOT", Path(tmp)
        ):
            local_id = "a" * 32
            remote_id = "b" * 32
            folder = Path(tmp) / local_id
            folder.mkdir()
            (folder / "result").write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "model_status": "completed",
                        "model": "flash",
                        "text": "local done",
                    }
                )
            )
            calls = []

            def forward(host, name, args):
                calls.append((host, name, args))
                return {
                    "status": "completed",
                    "model_status": "completed",
                    "model": "flash",
                    "text": "remote done",
                }

            with patch.dict(os.environ, {"OPENCODE_WORKER_HOSTS": "box"}), patch.object(
                control.remote, "forward", side_effect=forward
            ):
                got = worker.call(
                    "collect",
                    {
                        "jobs": [
                            {"id": local_id, "host": "local"},
                            {"id": remote_id, "host": "box"},
                        ],
                        "wait": 0,
                    },
                )
                self.assertEqual([r["id"] for r in got["jobs"]], [local_id, remote_id])
                self.assertEqual(got["jobs"][0]["state"], "awaiting_review")
                self.assertEqual(got["jobs"][1]["state"], "awaiting_review")
                self.assertEqual(calls, [("box", "result", {"id": remote_id, "wait": 0})])

                calls.clear()
                one = worker.call(
                    "collect",
                    {"host": "box", "jobs": [{"id": remote_id}], "wait": 0},
                )
                self.assertEqual(one["jobs"][0]["id"], remote_id)
                self.assertEqual(calls, [("box", "result", {"id": remote_id, "wait": 0})])

                calls.clear()
                repeat = worker.call(
                    "collect",
                    {
                        "jobs": [{"id": local_id, "host": "local"}],
                        "known": got["states"],
                        "wait": 0,
                    },
                )
                self.assertEqual(repeat["jobs"], [])

    def test_disallowed_remote_host_is_per_job_error(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            worker, "ROOT", Path(tmp)
        ), patch.dict(os.environ, {"OPENCODE_WORKER_HOSTS": ""}), patch.object(
            control.remote.subprocess, "run"
        ) as run:
            got = worker.call(
                "collect", {"jobs": [{"id": "b" * 32, "host": "box"}], "wait": 0}
            )
        run.assert_not_called()
        self.assertEqual(got["jobs"][0]["state"], "error")
        self.assertIn("Host not allowed", got["jobs"][0]["error"])

    def test_remote_cannot_recursively_collect(self):
        request = json.dumps({"name": "collect", "args": {"jobs": []}})
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(request)), redirect_stdout(out):
            control.single(worker.local_call)
        reply = json.loads(out.getvalue())
        self.assertEqual(reply["error"], "Nested forwarding disabled")


if __name__ == "__main__":
    unittest.main()
