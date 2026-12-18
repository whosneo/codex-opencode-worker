import json
import unittest

from summary import summarize


def lines(*events):
    return [json.dumps(e) for e in events]


class TestSummarize(unittest.TestCase):
    def test_last_text_capped_and_reasoning_hidden(self):
        events = lines(
            {"type": "text", "sessionID": "s", "part": {"text": "first"}},
            {"type": "reasoning", "sessionID": "s", "part": {"text": "secret"}},
            {"type": "text", "sessionID": "s", "part": {"text": "x" * 2000}},
        )
        r = summarize(events)
        self.assertEqual(
            set(r), {"session", "text", "finished", "tokens", "tools", "error"}
        )
        self.assertEqual(r["session"], "s")
        self.assertEqual(r["text"], "x" * 1500)
        self.assertNotIn("secret", r["text"])

    def test_error_and_private_fields(self):
        r = summarize(
            lines(
                {"type": "reasoning", "part": {"text": "hidden"}},
                {"type": "tool_use", "part": {"output": "private"}},
                {"type": "error", "error": {"name": "Failure"}},
            )
        )
        self.assertEqual(r["error"], "Failure")
        self.assertEqual(r["tools"], 1)
        self.assertFalse(r["finished"])
        self.assertEqual(r["text"], "")

    def test_invalid_lines_ignored(self):
        r = summarize(
            [
                "{bad",
                json.dumps({"type": "text", "sessionID": "s", "part": {"text": "ok"}}),
            ]
        )
        self.assertEqual(r["text"], "ok")

    def test_step_finish_sums_tokens_and_finished(self):
        events = lines(
            {
                "type": "step_finish",
                "sessionID": "s",
                "part": {"reason": "stop", "tokens": {"input": 10, "output": 5}},
            },
            {
                "type": "step_finish",
                "sessionID": "s",
                "part": {"reason": "tool", "tokens": {"input": 7, "output": 3}},
            },
            {
                "type": "step_finish",
                "sessionID": "s",
                "part": {"reason": "stop", "tokens": {"input": 2, "output": 1}},
            },
        )
        r = summarize(events)
        self.assertTrue(r["finished"])
        self.assertEqual(
            {k: r["tokens"][k] for k in ("input", "output")}, {"input": 19, "output": 9}
        )


if __name__ == "__main__":
    unittest.main()
