import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

import support  # noqa: F401  (sets the sandbox roots first)
import handoff


def deliver(event):
    output = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(event if isinstance(event, str) else json.dumps(event))), redirect_stdout(output):
        code = handoff.deliver()
    return code, output.getvalue()


class DeliverTests(unittest.TestCase):
    def test_delivers_pending_items_once_to_their_own_session(self):
        handoff.open_outbox("sess_a")
        item = handoff.add("sess_a", "finding", "Probe too strict", "Details", evidence=["/tmp/x.png"])
        code, other = deliver({"session_id": "sess_b"})
        self.assertEqual((code, other), (0, ""))
        code, output = deliver({"session_id": "sess_a"})
        self.assertEqual(code, 0)
        self.assertIn(item, output)
        self.assertIn("--note", output)
        self.assertEqual(handoff.items("sess_a")[0]["state"], "delivered")
        self.assertEqual(deliver({"session_id": "sess_a"})[1], "")

    def test_records_when_the_hook_saw_a_bound_session(self):
        self.assertIsNone(handoff.last_seen("sess_unbound"))
        deliver({"session_id": "sess_unbound"})
        self.assertIsNone(handoff.last_seen("sess_unbound"), "an unbound session must leave no trace")
        handoff.open_outbox("sess_bound")
        deliver({"session_id": "sess_bound"})
        self.assertIsNotNone(handoff.last_seen("sess_bound"))

    def test_bad_hook_input_never_blocks_the_prompt(self):
        for event in ("not json", json.dumps({"other": 1}), json.dumps({"session_id": "../x"}), json.dumps([1])):
            self.assertEqual(deliver(event), (0, ""))

    def test_decisions_keep_their_notes(self):
        item = handoff.add("sess_notes", "repo-change", "Add a log", "Body")
        handoff.mark("sess_notes", item, "rejected", note="Logs are enough already.")
        found = handoff.items("sess_notes")[0]
        self.assertEqual(found["state"], "rejected")
        self.assertEqual(found["history"][-1]["note"], "Logs are enough already.")

    def test_command_line_session_option(self):
        output = io.StringIO()
        with redirect_stdout(output):
            handoff.main(["--session", "sess_cli", "add", "--kind", "question", "--title", "T", "--body", "B"])
            handoff.main(["--session", "sess_cli", "list"])
        self.assertIn("question", output.getvalue())


if __name__ == "__main__":
    unittest.main()
