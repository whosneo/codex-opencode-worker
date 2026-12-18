import threading
import unittest

from batch import dispatch


class DispatchTest(unittest.TestCase):
    def test_runs_concurrently_and_preserves_order(self):
        cwd = "/tmp/project"
        tasks = [{"cwd": cwd, "task": f"task {i}", "model": "auto"} for i in range(4)]
        for i in range(1, 4):
            tasks[i]["host"] = f"h{i}"
        barrier = threading.Barrier(4)

        def submit(item):
            barrier.wait(timeout=2)
            return {"id": item["task"], "host": item.get("host"), "item": item}

        result = dispatch(tasks, submit)
        self.assertEqual([r["id"] for r in result], [f"task {i}" for i in range(4)])
        self.assertEqual([r["host"] for r in result], [None, "h1", "h2", "h3"])
        for i, job in enumerate(result):
            item = job["item"]
            self.assertIs(item["isolate"], True)
            self.assertEqual(item["cwd"], cwd)
            self.assertEqual(item["model"], "auto")
            self.assertNotIn("isolate", tasks[i])
            if i == 0:
                self.assertNotIn("host", item)
            else:
                self.assertEqual(item["host"], f"h{i}")

    def test_isolate_is_forced_true(self):
        seen = []

        def submit(item):
            seen.append(item)
            return {"id": "ok"}

        result = dispatch(
            [{"cwd": "/abs", "task": "do work", "isolate": False}], submit
        )
        self.assertEqual(result, [{"id": "ok"}])
        self.assertIs(seen[0]["isolate"], True)

    def test_submission_errors_are_per_item(self):
        def submit(item):
            if item["task"] == "bad":
                raise RuntimeError("submission failed")
            if item["task"] == "blank":
                raise RuntimeError()
            return {"id": item["task"], "model": "flash"}

        result = dispatch(
            [
                {"cwd": "/abs", "task": "one"},
                {"cwd": "/abs", "task": "bad"},
                {"cwd": "/abs", "task": "blank"},
                {"cwd": "/abs", "task": "two"},
            ],
            submit,
        )
        self.assertEqual(
            result,
            [
                {"id": "one", "model": "flash"},
                {"error": "submission failed"},
                {"error": "RuntimeError"},
                {"id": "two", "model": "flash"},
            ],
        )

    def test_validation_rejects_before_any_submit(self):
        calls = []

        def submit(item):
            calls.append(item)
            return {"id": "x"}

        invalid = [
            [],
            [{"cwd": "/abs", "task": "x"}] * 5,
            ({"cwd": "/abs", "task": "x"},),
            "not a list",
            [None],
            ["not a dict"],
            [{"task": "x"}],
            [{"cwd": "relative/path", "task": "x"}],
            [{"cwd": "/abs"}],
            [{"cwd": "/abs", "task": ""}],
            [{"cwd": "/abs", "task": "   "}],
            [{"cwd": "/abs", "task": 42}],
            [{"cwd": 123, "task": "x"}],
        ]
        for tasks in invalid:
            with self.assertRaises(ValueError, msg=repr(tasks)):
                dispatch(tasks, submit)
        self.assertEqual(calls, [])

    def test_session_and_retry_refused(self):
        calls = []

        def submit(item):
            calls.append(item)
            return {"id": "x"}

        for extra in (
            {"session": "ses_abc"},
            {"session": None},
            {"retry": "0123456789abcdef0123456789abcdef"},
            {"retry": None},
            {"session": "ses_abc", "retry": "x"},
        ):
            task = {"cwd": "/abs", "task": "x", **extra}
            with self.assertRaisesRegex(ValueError, "session or retry"):
                dispatch([task], submit)
        self.assertEqual(calls, [])

    def test_one_task_and_submit_must_be_callable(self):
        self.assertEqual(
            dispatch([{"cwd": "/", "task": "x"}], lambda item: {"id": "one"}),
            [{"id": "one"}],
        )
        with self.assertRaises(TypeError):
            dispatch([{"cwd": "/", "task": "x"}], None)


if __name__ == "__main__":
    unittest.main()
