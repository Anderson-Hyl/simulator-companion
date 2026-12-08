from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import support
import agents
import flow_runner
import handoff
import proposals
import sandbox
import side_chat
import simulator_lock
from server import Archive


def ask(chat, script):
    answer = chat.ask(json.dumps(script, ensure_ascii=False))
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

    def test_concurrent_developer_edits_and_staged_bytes_are_not_reverted(self):
        readme = self.project/"README.md"
        readme.write_text("staged work\n")
        support.git(self.project, "add", "README.md")
        readme.write_text("unstaged work\n")
        answer = self.chat.ask(json.dumps({"sleep": 30}))
        support.wait_for(lambda: self.chat.process is not None)
        readme.write_text("concurrent edit\n")
        scratch = self.project/"new-folder"
        scratch.mkdir()
        (scratch/"notes.txt").write_text("new work\n")
        self.chat.stop()
        support.wait_for(lambda: self.chat.turn is None, 20)
        record = next(r for r in self.chat.records() if r["id"] == answer)
        self.assertEqual(list(record["repositoryChanges"].values()), [["README.md", "new-folder/notes.txt"]])
        self.assertEqual(readme.read_text(), "concurrent edit\n")
        self.assertEqual(support.git(self.project, "show", ":README.md"), "staged work\n")
        self.assertTrue((scratch/"notes.txt").exists())
        item = next(i for i in handoff.items(self.session) if i["kind"] == "repository-changed")
        self.assertIn("No changes were reverted", item["body"])
        self.assertFalse(item.get("evidence"))

    def test_operate_repo_reporting_does_not_invoke_clean_filters(self):
        marker = self.workspace.directory/"filter-ran"
        (self.project/".gitattributes").write_text("README.md filter=report-sentinel\n")
        support.git(self.project, "add", ".gitattributes")
        support.git(self.project, "config", "filter.report-sentinel.clean", f"touch {shlex.quote(str(marker))}; cat")
        (self.project/"README.md").write_text("changed\n")
        os.utime(self.project/"README.md", (1, 1))
        with mock.patch.object(side_chat.paths, "ROOT", self.project):
            record = ask(self.chat, {})
        self.assertEqual(record["state"], "done")
        self.assertFalse(marker.exists())

    def test_operate_does_not_receive_reserved_runtime_input(self):
        with mock.patch.dict(os.environ, {"COMPANION_INPUT_DEMO": "disposable-input-sentinel"}):
            record = ask(self.chat, {"check_environment": "COMPANION_INPUT_DEMO"})
        self.assertEqual((record["state"], record["text"]), ("done", "absent"))

    def test_workspace_change_is_reported(self):
        ask(self.chat, {"write": [str(self.workspace.catalog)]})
        item = next(i for i in handoff.items(self.session) if i["kind"] == "companion-change")
        self.assertIn(str(self.workspace.catalog), item["body"])

    def test_outbox_item_from_the_agent(self):
        ask(self.chat, {"outbox": {"kind": "question", "title": "Should sign-out work offline?", "body": "Offline sign-out."}})
        self.assertEqual(handoff.items(self.session)[-1]["title"], "Should sign-out work offline?")

    def test_catalog_input_and_legacy_driver_trace_are_redacted_in_agent_context(self):
        plan = json.loads(json.dumps(support.CATALOG))
        command = {"on": "phone", "action": "type", "text": "catalog-sentinel-42"}
        plan["cases"]["A1"]["steps"][0]["commands"] = [command]
        directory = self.workspace.runs/"input-redaction"
        flow_runner.begin_run(directory, plan, json.dumps(plan))
        snapshot = directory/"catalog.snapshot.json"
        self.assertNotIn(command["text"], snapshot.read_text())
        snapshot.write_text(json.dumps(plan))  # A run saved by an older version.
        (directory/"events.jsonl").write_text(json.dumps({"kind": "observed", "case": "A1", "step": "open",
            "phase": "driver", "detail": "Phone · type ‘trace-sentinel-42’"}) + "\n")
        context = self.chat.references("[run input-redaction · case A1]", {"references": []})
        self.assertIn("[redacted]", context)
        self.assertNotIn(command["text"], context)
        self.assertNotIn("trace-sentinel-42", context)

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
        noon = datetime(2026, 11, 20, 12, 0).astimezone().isoformat(timespec="seconds")
        found = self.chat.find_evidence("`A1-open-phone.log` and `runner.log`", "", noon)
        self.assertEqual(found, {"A1-open-phone.log": f"/evidence/{newest_before.name}/A1-open-phone.log"})
        found = self.chat.find_evidence(f"In {older.name}: `A1-open-phone.log`, `runner.log`", "", noon)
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

    def test_pre_run_snapshot_error_records_failure_and_next_answer_works(self):
        with mock.patch.object(side_chat, "snapshot_repository", side_effect=RuntimeError("snapshot broke")):
            failed = ask(self.chat, {"answer": "not started"})
        self.assertEqual(failed["state"], "failed")
        self.assertIn("snapshot broke", failed["text"])
        state = self.chat.state()
        self.assertFalse(state["busy"])
        self.assertEqual(state["messages"][-1]["context"]["sections"], [])
        self.assertEqual(ask(self.chat, {"answer": "next"})["text"], "next")

    def test_partial_preflight_does_not_revert_main_session_edits(self):
        second = support.repository()
        sentinel = self.project/"README.md"
        snapshot = side_chat.snapshot_repository

        def fail_second(repository):
            if repository == second:
                sentinel.write_text("main session edit\n")
                raise RuntimeError("second snapshot broke")
            return snapshot(repository)

        with mock.patch.object(side_chat.SideChat, "repositories", new_callable=mock.PropertyMock, return_value=[self.project, second]), \
             mock.patch.object(side_chat, "snapshot_repository", side_effect=fail_second):
            failed = ask(self.chat, {"answer": "not started"})
        self.assertEqual(failed["state"], "failed")
        self.assertIn("second snapshot broke", failed["text"])
        self.assertEqual(sentinel.read_text(), "main session edit\n")
        self.assertEqual(handoff.items(self.session), [])
        self.assertEqual(ask(self.chat, {"answer": "next"})["text"], "next")

    def test_reporting_and_release_errors_do_not_skip_cleanup_or_the_next_turn(self):
        lock, extra = simulator_lock.path(), simulator_lock.path("release-error-sentinel")
        release = simulator_lock.release_owned

        def fail_one(lock_file, pids):
            if lock_file == extra:
                raise OSError("release broke")
            release(lock_file, pids)

        extra.touch()
        try:
            with mock.patch.object(self.chat, "report_repository_changes", side_effect=RuntimeError("report broke")), \
                 mock.patch.object(simulator_lock, "release_owned", side_effect=fail_one):
                failed = ask(self.chat, {"lock": True})
        finally:
            extra.unlink()
        self.assertEqual(failed["state"], "failed")
        self.assertIn("report broke", failed["text"])
        self.assertIn("release broke", failed["text"])
        self.assertFalse(lock.exists())
        self.assertFalse(self.chat.state()["busy"])
        self.assertEqual(ask(self.chat, {"answer": "next"})["text"], "next")

    def test_cleanup_never_removes_an_unrelated_stale_lock(self):
        unrelated = simulator_lock.path("unrelated-stale-lock")
        unrelated.write_text("0\n")
        try:
            self.assertEqual(ask(self.chat, {"lock": True})["state"], "done")
            self.assertEqual(unrelated.read_text(), "0\n")
            self.assertFalse(simulator_lock.path().exists())
        finally:
            unrelated.unlink(missing_ok=True)

    def test_stop_escalates_after_leader_exit_before_releasing_its_locks(self):
        lock = simulator_lock.path()
        child_lock = self.workspace.directory/"child-held"
        ready = self.workspace.directory/"child-ready"
        child = ("import fcntl, pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 f"fd=open({str(child_lock)!r}, 'w'); fcntl.flock(fd, fcntl.LOCK_EX); pathlib.Path({str(ready)!r}).touch(); time.sleep(30)")
        leader = ("import os, pathlib, subprocess, sys, time; "
                  f"pathlib.Path({str(lock)!r}).write_text(str(os.getpid())); "
                  f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)")
        self.workspace.config["chat"]["command"] = [sys.executable, "-c", leader]
        self.workspace.save()
        turn = self.chat.ask("Stop the process group")
        pgid = None
        try:
            support.wait_for(ready.exists)
            pgid = int(lock.read_text())
            with mock.patch.object(side_chat, "STOP_GRACE", 1):
                self.chat.stop()
                support.wait_for(lambda: self.chat.process is None, 0.8)
                self.assertIsNotNone(self.chat.turn)
                self.assertEqual(simulator_lock.file_owner(lock), pgid)
                self.assertFalse(simulator_lock.acquire(["default"]), "a second runner can reclaim the canceled turn's lock")
                support.wait_for(lambda: self.chat.turn is None, 5)
            self.assertFalse(lock.exists())
            with child_lock.open("r+") as stream:
                def child_exited():
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return True
                    except BlockingIOError:
                        return False
                support.wait_for(child_exited, 2)
            self.assertEqual(next(r for r in self.chat.records() if r["id"] == turn)["state"], "stopped")
        finally:
            if pgid is not None and self.chat.turn:
                side_chat.signal_groups((pgid,), signal.SIGKILL)
                support.wait_for(lambda: self.chat.turn is None, 5)

    def test_transcript_error_reports_in_memory_and_never_leaves_busy(self):
        append = self.chat.append

        def fail_on_assistant(record):
            if record["role"] == "assistant":
                raise OSError("disk full")
            append(record)

        with mock.patch.object(self.chat, "append", side_effect=fail_on_assistant):
            failed = ask(self.chat, {"answer": "unsaved"})
        self.assertEqual(failed["state"], "failed")
        self.assertIn("disk full", failed["text"])
        self.assertEqual(self.chat.state()["messages"][-1]["id"], failed["id"])
        self.assertEqual(ask(self.chat, {"answer": "next"})["text"], "next")

    def test_binding_takes_effect_without_a_restart(self):
        self.workspace.config["main"]["session"] = "sess_rebound"
        self.workspace.save()
        self.assertEqual(self.chat.state()["main"]["session"], "sess_rebound")


class ChatCommandTests(unittest.TestCase):
    def test_legacy_inference_and_read_only_preset_boundaries(self):
        which = lambda name: "/available/" + name
        for agent, flags in {
            "pi": ["--tools", "read", "--no-mcp", "--no-extensions"],
            "codex": ["read-only", "--ignore-user-config", "--ignore-rules", 'approval_policy="never"', "hooks", "computer_use"],
            "claude": ["Read,Grep,Glob", "--safe-mode", "--strict-mcp-config", "dontAsk"],
        }.items():
            with self.subTest(agent=agent):
                mode, _, command, neutral, error = agents.chat_settings({"agent": agent}, {}, which)
                self.assertEqual(mode, "ask")
                self.assertTrue(set(flags) <= set(command))
                self.assertFalse(any("dangerous" in part for part in command))
                self.assertEqual(neutral, agent == "codex")
                self.assertIsNone(error)
        for alias, agent in (("kiro", "kiro-cli"), ("antigravity", "agy")):
            mode, canonical, command, _, error = agents.chat_settings({"agent": alias}, {}, which)
            self.assertEqual((mode, canonical, command), ("ask", agent, None))
            self.assertIn("chat.readOnlyCommand", error)
        self.assertEqual(agents.chat_settings({"agent": "pi"}, {}, lambda name: None)[0], "ask")

    def test_unconfirmed_legacy_operate_setting_does_not_enable_live_actions(self):
        legacy = {"agent": "agy", "mode": "operate", "command": ["agy"]}
        self.assertEqual(agents.chat_settings(legacy, {})[0], "ask")
        self.assertEqual(agents.chat_settings(dict(legacy, operateConfirmed=True), {})[0], "operate")

    def test_explicit_override_precedence_and_validation(self):
        which = lambda name: None if name == "missing" else "/available/" + name
        override = {"mode": "ask", "agent": "pi", "readOnlyCommand": ["safe", "{output}"]}
        self.assertEqual(agents.chat_settings(override, {}, which)[2], ["/available/safe", "{output}"])
        for invalid in (None, [], "pi", [""], ["{prompt}"], ["pi", 4], ["missing"]):
            with self.subTest(invalid=invalid):
                mode, _, command, _, error = agents.chat_settings(dict(override, readOnlyCommand=invalid), {}, which)
                self.assertEqual((mode, command), ("ask", None))
                self.assertIn("chat.readOnlyCommand", error)

    def test_ask_target_wrapper_refuses_before_boot_or_evidence_setup(self):
        workspace, _, _ = support.workspace()
        turn = workspace.chat_directory/"never-created"
        env = dict(os.environ, COMPANION_CHAT_MODE="ask", COMPANION_WORKSPACE=str(workspace.directory), CHAT_TURN_DIR=str(turn))
        for args in (["--boot"], ["echo", "would run"]):
            completed = subprocess.run(["bash", str(side_chat.HERE/"simulators.sh"), *args], env=env, capture_output=True, text=True)
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("Switch the side chat to Operate", completed.stderr)
            self.assertFalse(turn.exists())


def proposal_text(*changes):
    return "Review this suggestion.\n\n```companion-proposals\n" + json.dumps({"summary": "Improve the feature pack", "changes": changes}) + "\n```\n\nOther evidence."


def proposal_change(path, content="replacement\n"):
    return dict(path=path, content=content, reason="Match the recorded evidence.")


class AskTests(unittest.TestCase):
    def setUp(self):
        self.workspace, self.session, self.project = support.workspace()
        self.workspace.config["chat"].update(mode="ask", readOnlyCommand=support.FAKE_READ_ONLY_AGENT)
        self.workspace.save()
        self.chat = side_chat.SideChat(self.workspace.directory)
        self.store = proposals.Proposals(self.workspace)

    def test_explicit_unavailable_ask_refuses_without_launch_or_fallback(self):
        self.workspace.config["chat"]["readOnlyCommand"] = ["no-such-companion-read-only-cli"]
        self.workspace.save()
        with mock.patch.object(side_chat.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(ValueError, "chat.readOnlyCommand"):
                self.chat.ask("Cannot launch")
            launch.assert_not_called()
        state = self.chat.state()
        self.assertEqual((state["mode"], state["configured"], state["askAvailable"], state["busy"]), ("ask", True, False, False))
        self.assertFalse(self.chat.transcript.exists())

    def test_ask_rejects_linked_transcript_and_ancestors_without_writing_to_repository(self):
        storage = self.workspace.chat_directory
        sentinel = self.project/"README.md"
        storage.mkdir()
        for symbolic in (True, False):
            with self.subTest(symbolic=symbolic):
                transcript = storage/"messages.jsonl"
                if symbolic:
                    transcript.symlink_to(sentinel)
                else:
                    os.link(sentinel, transcript)
                with self.assertRaisesRegex(ValueError, "Chat storage"):
                    self.chat.ask("Don't append to the sentinel")
                self.assertEqual(sentinel.read_text(), "project\n")
                transcript.unlink()
        (storage/"turns").symlink_to(self.project)
        with self.assertRaisesRegex(ValueError, "Chat storage"):
            self.chat.ask("Don't create a turn in the repository")
        self.assertFalse((storage/"messages.jsonl").exists())
        (storage/"turns").unlink()
        storage.rmdir()
        storage.symlink_to(self.project)
        with self.assertRaisesRegex(ValueError, "Chat storage"):
            self.chat.ask("Don't create chat state in the repository")
        self.assertEqual({entry.name for entry in self.project.iterdir()}, {".git", "README.md"})
        self.assertFalse(self.chat.state()["busy"])
        storage.unlink()
        self.assertEqual(ask(self.chat, {})["state"], "done")

    def test_output_flag_cannot_write_through_a_swapped_turn_directory(self):
        ready, proceed = (self.workspace.directory/name for name in ("adapter-ready", "adapter-proceed"))
        script = ("import sys, time; from pathlib import Path\n"
                  f"Path({str(ready)!r}).touch()\n"
                  f"while not Path({str(proceed)!r}).exists(): time.sleep(0.02)\n"
                  "Path(sys.argv[1]).write_text('protected output')\n")
        self.workspace.config["chat"]["readOnlyCommand"] = [sys.executable, "-c", script, "{output}"]
        self.workspace.save()
        sentinel = self.project/"answer.txt"
        sentinel.write_text("main session work")
        turn = self.chat.ask("Write only the answer file")
        directory = self.workspace.chat_directory/"turns"/turn
        moved = directory.with_name("moved-turn")
        try:
            support.wait_for(ready.exists, 5)
            directory.rename(moved)
            directory.symlink_to(self.project)
        finally:
            proceed.touch()
            support.wait_for(lambda: self.chat.turn is None, 5)
        self.assertEqual(sentinel.read_text(), "main session work")
        self.assertEqual((moved/"answer.txt").read_text(), "protected output")

    def test_ask_context_does_not_run_git_clean_filters(self):
        repository = support.repository()
        marker = self.workspace.directory/"filter-ran"
        (repository/".gitattributes").write_text("README.md filter=ask-sentinel\n")
        support.git(repository, "add", ".gitattributes")
        support.git(repository, "config", "filter.ask-sentinel.clean", f"touch {shlex.quote(str(marker))}; cat")
        (repository/"README.md").write_text("changed\n")  # Same size as the indexed version.
        os.utime(repository/"README.md", (1, 1))
        os.utime(self.workspace.brief, (1, 1))
        with mock.patch.object(side_chat.paths, "ROOT", repository):
            record = ask(self.chat, {})
        self.assertEqual(record["state"], "done")
        self.assertFalse(marker.exists())
        context = (self.workspace.chat_directory/"turns"/record["id"]/"context.md").read_text()
        self.assertIn("Engine commits after the brief", context)
        self.assertNotIn("Uncommitted engine changes", context)
        support.git(repository, "-c", "core.fsmonitor=false", "status", "--porcelain")
        self.assertTrue(marker.exists(), "fixture did not trigger the filter during Git status")

    def test_ask_git_metadata_cannot_write_ambient_or_configured_traces(self):
        engine = support.repository()
        os.utime(self.workspace.brief, (1, 1))
        classic, trace2, configured = (self.project/name for name in ("classic.trace", "event.trace", "configured.trace"))
        config = self.workspace.directory/"trace.gitconfig"
        config.write_text(f'[trace2]\nperfTarget = "{configured}"\n')
        home = self.workspace.directory/"trace-home"
        home.mkdir()
        (home/".gitconfig").write_text(f'[trace2]\nperfTarget = "{configured}"\n')

        def protected_files():
            return {p.relative_to(self.project): p.read_bytes() for p in self.project.rglob("*") if p.is_file()}

        baseline = protected_files()
        cases = (({"GIT_TRACE": str(classic), "GIT_TRACE2_EVENT": str(trace2)}, (classic, trace2)),
                 ({"GIT_TRACE": str(classic), "GIT_CONFIG_GLOBAL": str(config)}, (classic, configured)),
                 ({"HOME": str(home)}, (configured,)))
        for environ, traces in cases:
            with self.subTest(environ=environ), mock.patch.dict(os.environ, environ):
                # Protection discovery checks the project; commit context reads a separate engine checkout.
                with mock.patch.object(side_chat.paths, "ROOT", engine):
                    record = ask(self.chat, {})
                self.assertEqual(record["state"], "done")
                context = (self.workspace.chat_directory/"turns"/record["id"]/"context.md").read_text()
                self.assertIn(f"Engine commits after the brief ({engine})", context)
                self.assertEqual(protected_files(), baseline)
                for trace in traces:
                    self.assertFalse(trace.exists())
                # Verify this Git accepts the trace settings when deliberately run without isolation.
                try:
                    support.git(engine, "rev-parse", "--show-toplevel")
                    for trace in traces:
                        self.assertTrue(trace.is_file(), f"fixture did not enable {trace.name}")
                finally:
                    for trace in traces:
                        trace.unlink(missing_ok=True)

    def test_read_only_repository_discovery_survives_dubious_ownership(self):
        shared = support.repository()
        nested = shared/"packages"/"app"
        nested.mkdir(parents=True)
        refused = subprocess.CompletedProcess(["git"], 1, "", "fatal: detected dubious ownership")
        with mock.patch.object(sandbox.subprocess, "run", return_value=refused):
            self.assertEqual(sandbox.git_root(nested, read_only=True), shared.resolve())
            self.assertIsNone(sandbox.git_root(nested))
            self.assertTrue(proposals.overlaps_protected(self.workspace, shared/"pack"/"script.py"))

    def test_empty_successful_cli_output_is_a_failed_answer(self):
        record = ask(self.chat, {"answer": "", "exit": 0})
        self.assertEqual(record["state"], "failed")
        self.assertIn("empty answer", record["text"])
        self.assertFalse(self.chat.state()["busy"])
        self.assertEqual(ask(self.chat, {})["state"], "done")

    def test_read_only_override_supports_output_and_appended_prompt(self):
        script = ("import sys; from pathlib import Path; "
                  "assert sys.argv[2].startswith('You are the side chat'); "
                  "Path(sys.argv[1]).write_text('file answer')")
        self.workspace.config["chat"]["readOnlyCommand"] = [sys.executable, "-c", script, "{output}"]
        self.workspace.save()
        answer = ask(self.chat, {})
        self.assertEqual((answer["state"], answer["text"]), ("done", "file answer"))

    def test_ask_preflight_failure_recovers_without_snapshot_or_locks(self):
        with mock.patch.object(side_chat, "snapshot_repository") as snapshot, \
             mock.patch.object(self.chat, "companion_files") as scan, \
             mock.patch.object(simulator_lock, "owner") as owner, \
             mock.patch.object(simulator_lock, "release") as release:
            with mock.patch.object(self.chat, "context", side_effect=RuntimeError("context broke")):
                failed = ask(self.chat, {})
            self.assertEqual(failed["state"], "failed")
            self.assertIn("context broke", failed["text"])
            self.assertEqual(self.chat.state()["messages"][-1]["context"]["mode"], "ask")
            self.assertEqual(ask(self.chat, {})["state"], "done")
            for mocked in (snapshot, scan, owner, release):
                mocked.assert_not_called()

    def test_ask_context_and_manifest_are_saved_and_historical(self):
        run = self.workspace.runs/"20261120-100000-A1-x"
        run.mkdir()
        (run/"catalog.snapshot.json").write_text(json.dumps(support.CATALOG).replace("Tap Settings", "Historical tap"))
        (run/"events.jsonl").write_text(json.dumps(dict(kind="observed", case="A1", step="open", detail="historical")) + "\n")
        (self.workspace.runs/"linked").symlink_to(run)
        os.utime(self.workspace.brief, (1, 1))
        handoff.add(self.session, "finding", "Look here", "Read the evidence.")
        record = ask(self.chat, {"reference": f"[run {run.name} · case A1 · step open] [run linked · case A1]"})
        directory = self.workspace.chat_directory/"turns"/record["id"]
        context = (directory/"context.md").read_text()
        manifest = json.loads((directory/"context.json").read_text())
        self.assertIn(side_chat.PAGE_GUIDE.read_text(), context)
        self.assertIn("Historical tap", context)
        self.assertNotIn("### Targets (Simulators and macOS)", context)
        self.assertNotIn("### What you may change", context)
        self.assertEqual(manifest["pageGuideHash"], hashlib.sha256(side_chat.PAGE_GUIDE.read_bytes()).hexdigest())
        self.assertEqual((manifest["mode"], manifest["agent"], manifest["outboxCount"]), ("ask", "fake", 1))
        self.assertEqual(manifest["references"], [dict(run=run.name, case="A1", step="open")])
        self.assertIn(str(self.workspace.catalog), manifest["changedFiles"])
        self.assertIn("Page guide", manifest["sections"])
        self.assertIn(manifest["briefMtime"], context)
        self.workspace.brief.write_text("Later brief")
        self.chat.set_mode("operate", True)
        self.assertEqual(self.chat.state()["messages"][-1]["context"], manifest)

    def test_ask_summarization_and_answer_stay_on_pinned_adapter(self):
        for _ in range(3):
            ask(self.chat, {"answer": "long answer"})
        summarize = self.chat.summarize_if_needed

        def change_config_then_summarize(*args):
            self.workspace.config["chat"].update(mode="operate", operateConfirmed=True, command=["/usr/bin/false"])
            self.workspace.save()
            summarize(*args)

        with mock.patch.object(side_chat, "HISTORY_LIMIT", 10), mock.patch.object(side_chat, "KEEP_RECENT", 2), \
             mock.patch.object(self.chat, "summarize_if_needed", side_effect=change_config_then_summarize):
            record = ask(self.chat, {"answer": "pinned"})
        self.assertEqual((record["state"], record["text"]), ("done", "pinned"))
        self.assertIn("Ask summary from the read-only adapter.", [r["text"] for r in self.chat.records() if r["role"] == "summary"])
        self.assertEqual(self.chat.state()["mode"], "operate")
        self.assertEqual(self.chat.state()["messages"][-1]["context"]["mode"], "ask")

    def test_stop_before_spawn_and_after_process_exit(self):
        for stage, before_spawn in (("context", True), ("find_evidence", False)):
            entered, proceed = threading.Event(), threading.Event()
            original = getattr(self.chat, stage)

            def pause(*args):
                entered.set()
                self.assertTrue(proceed.wait(10))
                return original(*args)

            with self.subTest(stage=stage), mock.patch.object(self.chat, stage, side_effect=pause):
                turn = self.chat.ask(json.dumps({"answer": "partial"}))
                try:
                    self.assertTrue(entered.wait(10))
                    self.assertIsNone(self.chat.process)
                    self.assertTrue(self.chat.state()["busy"])
                    self.chat.stop()
                finally:
                    proceed.set()
                support.wait_for(lambda: not self.chat.state()["busy"])
                self.assertEqual(self.chat.state()["messages"][-1]["state"], "stopped")
                self.assertEqual((self.workspace.chat_directory/"turns"/turn/"answer.txt").stat().st_size == 0, before_spawn)
        self.assertEqual(ask(self.chat, {})["state"], "done")

    def test_stop_escalates_when_agent_ignores_sigterm(self):
        script = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('started', flush=True); time.sleep(30)"
        self.workspace.config["chat"]["readOnlyCommand"] = [sys.executable, "-c", script]
        self.workspace.save()
        turn = self.chat.ask("Stop test")
        answer = self.workspace.chat_directory/"turns"/turn/"answer.txt"
        support.wait_for(lambda: side_chat.read(answer) == "started\n")
        with mock.patch.object(side_chat, "STOP_GRACE", 0.05):
            self.chat.stop()
            support.wait_for(lambda: not self.chat.state()["busy"], 5)
        self.assertEqual(self.chat.state()["messages"][-1]["state"], "stopped")

    def test_ask_does_not_stream_raw_proposals_or_publish_stopped_or_failed_ones(self):
        answer = proposal_text(proposal_change("pack/new.py"))
        turn = self.chat.ask(json.dumps({"answer": answer, "activity": answer, "sleep": 30}))
        directory = self.workspace.chat_directory/"turns"/turn
        support.wait_for(lambda: side_chat.read(directory/"answer.txt"))
        pending = self.chat.state()["messages"][-1]
        self.assertEqual((pending["state"], pending["text"], pending["activity"]), ("running", "", ""))
        self.chat.stop()
        support.wait_for(lambda: not self.chat.state()["busy"])
        self.assertEqual(self.chat.state()["messages"][-1]["state"], "stopped")
        self.assertIsNone(self.store.get(turn))
        failed = ask(self.chat, {"answer": answer, "exit": 1})
        self.assertEqual(failed["state"], "failed")
        self.assertIsNone(self.store.get(failed["id"]))

    def test_malformed_proposals_are_stripped_without_losing_answer(self):
        for answer in ("Before\n```companion-proposals\ninvalid\n```\nAfter",
                       proposal_text(proposal_change("pack/new")) * 2,
                       proposal_text(proposal_change("../README.md")),
                       "Before\n```companion-proposals\nmissing closing fence"):
            with self.subTest(answer=answer):
                record = ask(self.chat, {"answer": answer})
                self.assertNotIn("```", record["text"])
                self.assertIn("Proposal ignored:", record["text"])
                self.assertIsNone(self.store.get(record["id"]))
        self.assertIn("Before", record["text"])

    def test_proposal_apply_reject_backup_outbox_and_hash_conflict(self):
        pack = self.workspace.directory/"pack"
        pack.mkdir()
        old = pack/"old.py"
        old.write_text("old bytes\n")
        old.chmod(0o755)
        changes = [proposal_change(p) for p in ("pack/old.py", "pack/new.py", "catalog.json", "pack/reject.py", "pack/stale.py")]
        record = ask(self.chat, {"answer": proposal_text(*changes)})
        turn = record["id"]
        self.assertEqual(record["text"], "Review this suggestion.\n\n\n\nOther evidence.")
        self.assertEqual(old.read_text(), "old bytes\n")
        self.assertEqual(handoff.items(self.session), [])
        existing, new, catalog, rejected, stale = self.chat.state()["messages"][-1]["proposals"]["changes"]
        self.chat.set_mode("operate", True)  # Stored proposals are independent of the current mode.
        self.assertEqual(self.chat.proposal_action(turn, existing["id"], True), "applied")
        self.assertEqual(old.read_text(), "replacement\n")
        self.assertEqual(old.stat().st_mode & 0o777, 0o755)
        backups = self.workspace.chat_directory/"backups"/turn
        self.assertEqual((backups/(existing["id"] + ".before")).read_text(), "old bytes\n")
        with self.assertRaisesRegex(RuntimeError, "no longer pending"):
            self.chat.proposal_action(turn, existing["id"], True)
        self.chat.proposal_action(turn, new["id"], True)
        self.assertTrue((backups/(new["id"] + ".absent")).is_file())
        with self.assertRaisesRegex(ValueError, "catalog change separately"):
            self.chat.proposal_action(turn, catalog["id"], True)
        self.assertEqual(json.loads(self.workspace.catalog.read_text()), support.CATALOG)
        self.assertEqual(self.chat.proposal_action(turn, catalog["id"], True, True), "applied")
        self.assertEqual(self.workspace.catalog.read_text(), "replacement\n")
        self.assertEqual(self.chat.proposal_action(turn, rejected["id"], False), "rejected")
        self.assertFalse((pack/"reject.py").exists())
        (pack/"stale.py").write_text("user changed")
        with self.assertRaisesRegex(RuntimeError, "changed since"):
            self.chat.proposal_action(turn, stale["id"], True)
        self.assertEqual((pack/"stale.py").read_text(), "user changed")
        self.assertEqual([i["kind"] for i in handoff.items(self.session)], ["companion-change"] * 3)
        self.chat.send(turn)  # Applying a proposal is not the manual Send action.

    def test_proposal_paths_exclude_symlinks_duplicates_app_pack_brief_and_git_roots(self):
        pack = self.workspace.directory/"pack"
        pack.mkdir()
        (pack/"folder-link").symlink_to(self.project)
        (pack/"dangling").symlink_to(pack/"does-not-exist")
        (pack/"folder").mkdir()
        (pack/"repo"/"nested").mkdir(parents=True)
        support.git(pack/"repo", "init", "-q")
        self.workspace.config.update(pack=str(pack/"shared"), brief="pack/brief.md", repositories=[str(pack/"repo"/"nested")])
        for path in ("pack//test", "pack/./test", "pack/../test", "/pack/test", ".chat/file", "catalog.json/other",
                     "pack/folder-link/README.md", "pack/dangling", "pack/folder", "pack/shared/probe.py", "pack/brief.md", "pack/repo/other.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.store.parse(proposals.split(proposal_text(proposal_change(path)))[1])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.store.parse(proposals.split(proposal_text(proposal_change("pack/Test"), proposal_change("pack/test")))[1])
        self.workspace.config["pack"] = str(pack)
        with self.assertRaisesRegex(ValueError, "protected"):
            self.store.parse(proposals.split(proposal_text(proposal_change("pack/script.py")))[1])

    def test_apply_revalidates_ancestor_after_publication_intent(self):
        pack = self.workspace.directory/"pack"
        pack.mkdir()
        (pack/"script.py").write_text("old")
        target = self.project/"script.py"
        target.write_text("not a companion file")
        turn = ask(self.chat, {"answer": proposal_text(proposal_change("pack/script.py"))})["id"]
        change = self.store.get(turn)["changes"][0]
        save = self.store.save

        def swap(turn, data):
            save(turn, data)
            if data["changes"][0]["status"] == "publishing":
                pack.rename(pack.with_name("old-pack"))
                pack.symlink_to(self.project)

        with mock.patch.object(self.store, "save", side_effect=swap), self.assertRaises(ValueError):
            self.store.act(turn, change["id"], True)
        self.assertEqual(target.read_text(), "not a companion file")
        self.assertFalse(handoff.items(self.session))

    def test_apply_requires_a_live_main_session_binding(self):
        turn = ask(self.chat, {"answer": proposal_text(proposal_change("pack/unbound.py"))})["id"]
        change = self.store.get(turn)["changes"][0]
        self.workspace.config.pop("main")
        self.workspace.save()
        with self.assertRaisesRegex(ValueError, "companion bind"):
            self.chat.proposal_action(turn, change["id"], True)
        self.assertFalse((self.workspace.directory/"pack").exists())
        self.assertEqual(handoff.items(self.session), [])

    def test_apply_outbox_failure_is_not_retriable_or_a_hash_conflict(self):
        turn = ask(self.chat, {"answer": proposal_text(proposal_change("pack/fresh.py"))})["id"]
        change = self.store.get(turn)["changes"][0]
        with mock.patch.object(handoff, "add", side_effect=OSError("outbox broken")):
            with self.assertRaisesRegex(OSError, "file was written, but the outbox"):
                self.store.act(turn, change["id"], True)
        self.assertEqual(self.store.get(turn)["changes"][0]["status"], "applied-unreported")
        target = self.workspace.directory/"pack"/"fresh.py"
        self.assertEqual(target.read_text(), "replacement\n")
        with self.assertRaisesRegex(RuntimeError, "no longer pending"):
            self.store.act(turn, change["id"], True)


if __name__ == "__main__":
    unittest.main()
