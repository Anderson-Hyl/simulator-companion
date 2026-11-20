import json
import os
from pathlib import Path
import time
import unittest

import support
import handoff
import side_chat
import simulator_lock
from server import Archive


def ask(chat, script):
    answer = chat.ask(json.dumps(script))
    support.wait_for(lambda: chat.turn is None, 40)
    return next(r for r in chat.records() if r["id"] == answer)


class SideChatTests(unittest.TestCase):
    def setUp(self):
        self.workspace, self.session, self.project = support.workspace()
        self.chat = side_chat.SideChat(self.workspace.directory)

    def test_answer_and_send_to_main_session(self):
        record = ask(self.chat, {"answer": "**Done**"})
        self.assertEqual((record["state"], record["text"]), ("done", "**Done**"))
        item = self.chat.send(record["id"])
        self.assertEqual(handoff.items(self.session)[-1]["id"], item)
        with self.assertRaises(ValueError):
            self.chat.send(record["id"])

    def test_main_session_reasons_reach_the_next_turn(self):
        item = handoff.add(self.session, "finding", "Widen the probe window", "Body")
        handoff.mark(self.session, item, "rejected", note="The window is right; the precondition was missing.")
        record = ask(self.chat, {"answer": "ok"})
        context = (self.workspace.chat_directory/"turns"/record["id"]/"context.md").read_text()
        self.assertIn("The window is right; the precondition was missing.", context)
        self.assertIn(item, context)

    def test_changes_after_the_brief_are_listed(self):
        brief = self.workspace.brief
        os.utime(brief, (time.time() - 60, time.time() - 60))
        (self.workspace.directory/"catalog.json").write_text(json.dumps(support.CATALOG))
        record = ask(self.chat, {"answer": "ok"})
        context = (self.workspace.chat_directory/"turns"/record["id"]/"context.md").read_text()
        self.assertIn("## Changed since the brief", context)
        self.assertIn(str(self.workspace.directory/"catalog.json"), context)

    def test_repository_change_is_reported_with_its_diff(self):
        record = ask(self.chat, {"write": [str(self.project/"README.md")]})
        self.assertEqual(list(record["repositoryChanges"].values()), [["README.md"]])
        item = next(i for i in handoff.items(self.session) if i["kind"] == "repository-changed")
        self.assertIn("changed by the side chat", Path(item["evidence"][0]).read_text())

    def test_workspace_change_is_reported(self):
        ask(self.chat, {"write": [str(self.workspace.catalog)]})
        item = next(i for i in handoff.items(self.session) if i["kind"] == "companion-change")
        self.assertIn(str(self.workspace.catalog), item["body"])

    def test_outbox_item_from_the_agent(self):
        ask(self.chat, {"outbox": {"kind": "question", "title": "Which device notifies?", "body": "Arrival."}})
        self.assertEqual(handoff.items(self.session)[-1]["title"], "Which device notifies?")

    def test_evidence_named_in_an_answer_links_to_its_run(self):
        run = self.workspace.runs/"20261120-100000-A1-x"
        run.mkdir()
        (run/"A1+open+phone.png").write_bytes(b"png")
        record = ask(self.chat, {"answer": "See `A1+open+phone.png`, not `missing.png` or `notes`."})
        self.assertEqual(record["evidence"], {"A1+open+phone.png": f"/evidence/{run.name}/A1+open+phone.png"})

    def test_evidence_prefers_the_run_an_answer_names_and_never_a_later_one(self):
        older, newest_before, later = (self.workspace.runs/name for name in
                               ("20261120-090000-A1-a", "20261120-091000-A1-b", "20261120-235900-A1-c"))
        for run in (older, newest_before, later):
            run.mkdir()
            (run/"A1-open-phone.log").write_text("log")
            (run/"runner.log").write_text("log")
        found = self.chat.find_evidence("`A1-open-phone.log` and `runner.log`", "", "2026-11-20T12:00:00+08:00")
        self.assertEqual(found, {"A1-open-phone.log": f"/evidence/{newest_before.name}/A1-open-phone.log"})
        found = self.chat.find_evidence(f"In {older.name}: `A1-open-phone.log`, `runner.log`", "", "2026-11-20T12:00:00+08:00")
        self.assertEqual(found, {"A1-open-phone.log": f"/evidence/{older.name}/A1-open-phone.log",
                                 "runner.log": f"/evidence/{older.name}/runner.log"})

    def test_stop_ends_the_turn_and_frees_the_simulators(self):
        answer = self.chat.ask(json.dumps({"lock": True, "sleep": 30}))
        support.wait_for(lambda: simulator_lock.owner() is not None, 20)
        archive = Archive(self.workspace)
        archive.chat = self.chat
        with self.assertRaisesRegex(RuntimeError, "side chat is using the simulators"):
            archive.start("A1")
        self.chat.stop()
        support.wait_for(lambda: self.chat.turn is None, 20)
        record = next(r for r in self.chat.records() if r["id"] == answer)
        self.assertEqual(record["state"], "stopped")
        self.assertIsNone(simulator_lock.owner())

    def test_long_conversations_are_summarized(self):
        limit, keep = side_chat.HISTORY_LIMIT, side_chat.KEEP_RECENT
        side_chat.HISTORY_LIMIT, side_chat.KEEP_RECENT = 10, 2
        try:
            for _ in range(4):
                ask(self.chat, {"answer": "a long enough answer"})
        finally:
            side_chat.HISTORY_LIMIT, side_chat.KEEP_RECENT = limit, keep
        self.assertTrue(any(r["role"] == "summary" for r in self.chat.records()))

    def test_binding_takes_effect_without_a_restart(self):
        self.workspace.config["main"]["session"] = "sess_rebound"
        self.workspace.save()
        self.assertEqual(self.chat.state()["main"]["session"], "sess_rebound")


if __name__ == "__main__":
    unittest.main()
