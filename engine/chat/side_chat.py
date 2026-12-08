"""One workspace conversation, with pinned Ask and Operate adapters and saved context per turn."""
from collections import deque
from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import uuid

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import agents  # noqa: E402
import chat_storage  # noqa: E402
import handoff  # noqa: E402
import paths  # noqa: E402
import sandbox  # noqa: E402
from sandbox import snapshot_repository  # noqa: E402
from timeline import redact_catalog_input, redact_driver_event  # noqa: E402
from proposals import IDENTIFIER, Proposals, overlaps_protected, split as split_proposals  # noqa: E402
import simulator_lock  # noqa: E402
from workspace import Workspace, run_started  # noqa: E402

# Characters of conversation sent with each turn before older messages are summarized.
HISTORY_LIMIT = 60_000
KEEP_RECENT = 6
MESSAGE_LIMIT = 16_000
# Folders whose changes are evidence or chat state, not companion edits worth reporting.
UNREPORTED = {"runs", ".chat", ".fixtures", "__pycache__", ".git", ".server.json", ".server.log", ".run-admission.lock"}
REFERENCE = re.compile(r"\[run (\S+) · case (\S+)(?: · step (\S+))?\]")
CODE_SPAN = re.compile(r"`([^`\n]{1,300})`")
# Files a run folder holds that the page can show: screenshots, logs, proofs and trees.
EVIDENCE_SUFFIXES = {".png", ".txt", ".log", ".json", ".md"}
# Files every run folder has; a bare mention cannot say which run it means.
RUN_FILES = {"runner.log", "report.md", "events.jsonl"}
# How many earlier runs a bare file name is looked up in.
EVIDENCE_RUNS = 20
CHANGED_LIMIT = 40
PAGE_GUIDE = paths.ROOT/"references"/"page.md"
STOP_GRACE = 2
PROMPT = ("You are the side chat of a simulator test companion. First read {context}: it holds your "
          "instructions, the context and the conversation. Then answer the latest user message at its end, "
          "in the language that message is written in.")


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class TurnStopped(Exception):
    pass


class SideChat:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.workspace = Workspace(self.root)
        self.loaded = self.workspace.config_path.stat().st_mtime_ns
        self.directory = self.workspace.chat_directory
        self.transcript = self.directory/"messages.jsonl"
        self.guard = threading.Lock()
        self.process = None
        self.turn = None
        self.stopping = False
        self.evidence_cache = {}
        self.failures = deque(maxlen=8)

    def refresh(self):
        """Reread companion.json when it changed, for example after `companion bind`."""
        if self.turn:
            return self.workspace  # The admitted turn owns this workspace snapshot.
        stamp = self.workspace.config_path.stat().st_mtime_ns
        if stamp != self.loaded:
            self.workspace, self.loaded = Workspace(self.root), stamp
        return self.workspace

    @property
    def companion(self):
        return self.workspace.directory

    @property
    def brief(self):
        return self.workspace.brief.resolve()

    @property
    def session(self):
        return self.workspace.main.get("session")

    @property
    def lock_keys(self):
        return simulator_lock.keys_for_workspace(self.workspace)

    @property
    def repositories(self):
        """The project repositories plus the engine itself: the side chat may change neither."""
        found = []
        for candidate in list(self.workspace.repositories) + [paths.ROOT]:
            resolved = sandbox.git_root(candidate, read_only=True) or candidate.resolve()
            if resolved.is_dir() and resolved not in found:
                found.append(resolved)
        return found

    def outbox(self):
        return handoff.items(self.session) if self.session else []

    # Transcript

    def records(self):
        try:
            with chat_storage.directory(self.directory) as parent:
                lines = chat_storage.read_text(parent, self.transcript.name).splitlines()
        except FileNotFoundError:
            lines = []
        records = []
        for line in lines:
            try:
                record = json.loads(line)
                if isinstance(record, dict) and "id" in record:
                    records.append(record)
            except ValueError:
                continue  # A failed append can leave an incomplete line.
        failures = {r["id"]: r for r in self.failures}
        recorded = {r["id"] for r in records}
        return [failures.get(r["id"], r) for r in records] + [r for k, r in failures.items() if k not in recorded]

    def append(self, record):
        with chat_storage.directory(self.directory) as parent, chat_storage.regular_file(parent, self.transcript.name, "ab+") as stream:
            separator = b""
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    separator = b"\n"
            stream.write(separator + (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))

    def write_turn(self, name, text):
        chat_storage.write_text(self.turn["fd"], name, text)

    def read_turn(self, name):
        try:
            return chat_storage.read_text(self.turn["fd"], name)
        except FileNotFoundError:
            return ""

    def state(self):
        with self.guard:
            self.refresh()
            turn = self.turn
            mode, agent, safe, _, ask_error = (turn["settings"] if turn else
                                               agents.chat_settings(self.workspace.chat, self.workspace.main))
            try:
                records = self.records()
            except (OSError, ValueError):
                records = list(self.failures)
            try:
                outbox = self.outbox()
                outbox_error = None
            except (OSError, ValueError) as error:
                outbox, outbox_error = [], f"Could not read the outbox: {error}"
            sent = {item.get("chatMessage"): item["state"] for item in outbox}
            messages = [self.message(r, sent.get(r["id"])) for r in records]
            if turn:
                activity = last_line(self.read_turn("activity.txt")) if mode == "operate" else ""
                text = self.read_turn("answer.txt") if mode == "operate" else ""
                messages.append(dict(id=turn["id"], role="assistant", state="running", time=turn["time"],
                                     agent=agent, text=text, activity=activity))
            # Listing existing locks must not create a lock directory in Ask.
            owner = (simulator_lock.owner(self.lock_keys) or simulator_lock.owner()) if mode == "operate" else None
            holder = "chat" if owner and self.owns_lock(owner) else "run" if owner else ""
            main = dict(agent=self.workspace.main.get("agent", ""), session=self.session or "",
                        seen=handoff.last_seen(self.session) if self.session else None)
            operate = bool(self.workspace.chat.get("command"))
            configured = operate or bool(safe) or "mode" in self.workspace.chat or "readOnlyCommand" in self.workspace.chat
            return dict(configured=configured, mode=mode, askAvailable=bool(safe), askError=ask_error,
                        operateAvailable=operate, stopping=self.stopping, agent=agent, busy=bool(turn),
                        messages=messages, main=main, simulators=holder, outboxError=outbox_error,
                        outbox=[{k: i.get(k) for k in ("id", "kind", "title", "state", "source", "time", "chatMessage", "history")}
                                for i in outbox])

    def message(self, record, sent):
        try:
            evidence = self.evidence_for(record)
        except (OSError, ValueError):
            evidence = {}
        message = dict(record, sent=sent, evidence=evidence)
        if record["role"] == "assistant" and IDENTIFIER.fullmatch(record["id"]):
            try:
                with chat_storage.directory(self.directory/"turns"/record["id"]) as parent:
                    message["context"] = json.loads(chat_storage.read_text(parent, "context.json"))
            except (OSError, ValueError):
                pass  # Legacy turns have no manifest.
            if record.get("state") == "done":
                try:
                    message["proposals"] = Proposals(self.workspace).get(record["id"])
                except (OSError, ValueError):
                    message["proposalNote"] = "The stored proposals could not be read."
        return message

    def owns_lock(self, pid):
        turn = self.turn
        return bool(turn and turn["settings"][0] == "operate" and pid in turn["processes"])

    # Actions from the page

    def ask(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > MESSAGE_LIMIT:
            raise ValueError(f"Write a message of at most {MESSAGE_LIMIT} characters.")
        with self.guard:
            if self.turn:
                raise RuntimeError("The side chat is still answering.")
            workspace = self.refresh()
            settings = agents.chat_settings(workspace.chat, workspace.main)
            mode, agent, safe, _, ask_error = settings
            if mode == "ask" and not safe:
                raise ValueError(ask_error)
            command = safe if mode == "ask" else workspace.chat.get("command")
            if not command:
                raise ValueError("Set chat.command in companion.json to use Operate.")
            question = dict(id=uuid.uuid4().hex[:10], role="user", text=text.strip(), time=now())
            answer = uuid.uuid4().hex[:10]
            directory = self.directory/"turns"/answer
            if overlaps_protected(workspace, self.directory):
                raise ValueError("Chat storage overlaps a protected path; keep .chat inside a separate workspace.")
            with chat_storage.directory(self.directory, create=True) as parent:
                try:
                    with chat_storage.regular_file(parent, self.transcript.name, "rb"):
                        pass
                except FileNotFoundError:
                    pass
            with chat_storage.directory(directory.parent, create=True) as parent:
                fd = chat_storage.new_turn(parent, answer)
            try:
                manifest = dict(mode=mode, agent=agent, briefPath=None, briefMtime=None, changedFiles=[],
                                references=[], pageGuideHash=None, outboxCount=None, sections=[])
                self.append(question)
                chat_storage.write_text(fd, "context.json", manifest_text(manifest))
            except BaseException:
                os.close(fd)
                raise
            self.turn = dict(id=answer, fd=fd, time=now(), processes={}, settings=settings,
                             command=tuple(command), manifest=manifest, escalation=None, groups_closed=False)
            self.stopping = False
        worker = threading.Thread(target=self.answer, args=(question, directory), daemon=True)
        try:
            worker.start()
        except RuntimeError as error:
            self.finish(question, directory, "failed", f"The side chat could not start: {error}", {}, None)
        return answer

    def stop(self):
        with self.guard:
            if not self.turn:
                raise RuntimeError("The side chat is not answering.")
            if self.stopping:
                return
            turn = self.turn
            self.stopping = True
            if turn["processes"] and not turn["groups_closed"]:
                signal_groups(turn["processes"], signal.SIGTERM)
                timer = threading.Timer(STOP_GRACE, signal_groups, args=(tuple(turn["processes"]), signal.SIGKILL))
                timer.daemon = True
                turn["escalation"] = timer
                timer.start()

    def stop_process_groups(self):
        with self.guard:
            self.turn["groups_closed"] = True
            timer = self.turn["escalation"]
            if timer is None:
                # Do not leave a same-group tool behind after a normal or failed answer either.
                signal_groups(self.turn["processes"], signal.SIGKILL)
                return
        timer.join()

    def set_mode(self, mode, confirmed):
        if mode not in agents.CHAT_MODES or confirmed is not True:
            raise ValueError("Select and confirm Ask or Operate mode.")
        with self.guard:
            if self.turn:
                raise RuntimeError("Stop the current answer or wait for it to finish before switching modes.")
            workspace = Workspace(self.root)
            workspace.config["chat"] = dict(workspace.chat, mode=mode, operateConfirmed=(mode == "operate"))
            workspace.save()
            self.workspace = workspace
            self.loaded = workspace.config_path.stat().st_mtime_ns
            return mode

    def proposal_action(self, turn, change, apply, confirmed=False):
        with self.guard:
            if apply and self.turn:
                raise RuntimeError("Wait for the answer to finish before applying a proposal.")
            if not any(r["id"] == turn and r["role"] == "assistant" and r["state"] == "done" for r in self.records()):
                raise ValueError("Choose a proposal from a finished answer.")
            return Proposals(Workspace(self.root)).act(turn, change, apply, confirmed)

    def send(self, message):
        with self.guard:
            record = next((r for r in self.records() if r["id"] == message and r["role"] == "assistant"), None)
            if not record or not record["text"].strip():
                raise ValueError("Choose a finished answer to send.")
            session = self.refresh().main.get("session")
            if not session:
                raise ValueError("This workspace is not bound to a main session. Run `companion bind` there first.")
            if any(item.get("chatMessage") == message for item in handoff.items(session)):
                raise ValueError("This answer is already in the outbox.")
            first = record["text"].strip().splitlines()[0]
            return handoff.add(session, "chat-answer", first[:80], record["text"], source="user", chat_message=message,
                               companion=self.companion)

    # One turn

    def answer(self, question, directory):
        mode, agent, *_ = self.turn["settings"]
        manifest = self.turn["manifest"]
        repositories, before, changed_repositories = {}, None, {}
        state, text, proposal, evidence = "failed", "", None, {}
        errors = []

        def attempt(stage, action):
            try:
                return action()
            except Exception as error:
                errors.append(f"{stage}: {error}")
                return None

        try:
            self.refresh()
            manifest.update(briefPath=str(self.brief), briefMtime=stamp(self.brief))
            self.write_turn("context.json", manifest_text(manifest))
            if self.stopping:
                raise TurnStopped()
            if mode == "operate":
                before = self.companion_files()
                for repository in self.repositories:
                    repositories[repository] = snapshot_repository(repository)
            self.summarize_if_needed(directory, question["id"])
            context = directory/"context.md"
            self.write_turn(context.name, self.context(question, manifest))
            self.write_turn("context.json", manifest_text(manifest))
            code = self.run(PROMPT.format(context=context), directory, directory/"answer.txt")
            text = self.read_turn("answer.txt").strip()
            state = "stopped" if self.stopping else "done" if code == 0 else "failed"
            if state == "done" and not text:
                state, text = "failed", "The agent CLI exited successfully but returned an empty answer. Check the configured command."
            if mode == "ask":
                text, blocks = split_proposals(text)
                if blocks and state == "done":
                    try:
                        proposal = Proposals(self.workspace).parse(blocks)
                    except (ValueError, OSError) as error:
                        text = (text + f"\n\nProposal ignored: {error}").strip()
            if state == "failed" and not text:
                text = f"The agent CLI exited with status {code}."
                if mode == "operate":
                    text += "\n" + "\n".join(self.read_turn("activity.txt").splitlines()[-12:])
        except TurnStopped:
            state = "stopped"
        except Exception as error:
            errors.append(f"The side chat could not run: {error}")
        finally:
            try:
                processes = self.turn["processes"]
                if processes:
                    attempt("Could not stop agent process groups", self.stop_process_groups)
                if mode == "operate" and processes:
                    changed_repositories = attempt("Could not report repository changes",
                                                   lambda: self.report_repository_changes(repositories, directory)) or {}
                    attempt("Could not report companion changes", lambda: self.report_companion_changes(before, question, directory))
                    # Do this before reaping the leaders: shlock still sees those PIDs as live.
                    files = attempt("Could not list target lock files", lambda: list(paths.LOCKS.glob("*.lock"))) or []
                    for lock_file in files:
                        attempt("Could not release target lock file", lambda: simulator_lock.release_owned(lock_file, processes))
                for process in processes.values():
                    attempt("Could not reap the agent process", lambda: process.wait(timeout=STOP_GRACE))
                evidence = attempt("Could not identify evidence", lambda: self.find_evidence(text, question["text"])) or {}
            except Exception as error:
                errors.append(f"The side chat could not finish cleanup: {error}")
            finally:
                fields = dict(evidence=evidence, agent=agent, **({"repositoryChanges": changed_repositories} if changed_repositories else {}))
                self.finish(question, directory, "failed" if errors else state, "\n\n".join([*errors, text]).strip(), fields, proposal)

    def finish(self, question, directory, state, text, fields, proposal):
        with self.guard:
            try:
                if self.stopping and state == "done":
                    state = "stopped"
                store = Proposals(self.workspace)
                if state == "done" and proposal:
                    try:
                        store.save(directory.name, proposal)
                    except Exception as error:
                        state, text = "failed", (text + f"\n\nCould not save proposals: {error}").strip()
                record = dict(id=directory.name, role="assistant", text=text, state=state, time=now(), replyTo=question["id"], **fields)
                try:
                    self.append(record)
                except Exception as error:
                    state = "failed"
                    self.failures.append(dict(record, state=state, text=(f"Could not save the answer: {error}\n\n" + text[:4000]).strip()))
                if proposal and state != "done":
                    try:
                        store.discard(directory.name)
                    except (OSError, ValueError):
                        pass  # The server only exposes proposals for completed answers.
            finally:
                fd = self.turn["fd"]
                self.turn, self.process, self.stopping = None, None, False
                os.close(fd)

    def report_companion_changes(self, before, question, directory):
        files = sorted({path for path, _ in set(before.items()) ^ set(self.companion_files().items())})
        if files and self.session:
            handoff.add(self.session, "companion-change", f"Side chat changed {len(files)} companion file(s)",
                        "Changed during the answer to: " + question["text"][:300] + "\n\nFiles:\n" + "\n".join(files),
                        evidence=files, source="auto", chat_message=directory.name, companion=self.companion)

    def report_repository_changes(self, before, directory):
        """Report concurrent host changes without reverting or copying their contents into chat evidence."""
        changes = {}
        for repository, earlier in before.items():
            files, metadata_changed = sandbox.repository_changes(earlier, snapshot_repository(repository))
            if not files and not metadata_changed:
                continue
            changes[str(repository)] = files
            body = (f"Repository {repository} changed while the side chat answered. No changes were reverted.\n"
                    + ("Git HEAD or the index changed.\n" if metadata_changed else "")
                    + ("Files:\n" + "\n".join(files) if files else ""))
            if self.session:
                handoff.add(self.session, "repository-changed", "Repository changed during side chat",
                            body, source="auto", chat_message=directory.name, companion=self.companion)
        return changes

    def run(self, prompt, directory, output):
        template = self.turn["command"]
        mode, _, _, neutral_cwd, _ = self.turn["settings"]
        with ExitStack() as files:
            # An adapter opening {output} must not be able to write through a swapped workspace ancestor.
            stage = (files.enter_context(tempfile.TemporaryDirectory(prefix="companion-chat-output-", dir=Path("/tmp").resolve()))
                     if "{output}" in template else None)
            target = Path(stage)/output.name if stage else output
            command = [prompt if part == "{prompt}" else str(target) if part == "{output}" else str(part) for part in template]
            if "{prompt}" not in template:
                command.append(prompt)
            environment = dict(paths.child_environment(), COMPANION_CHAT_MODE=mode, COMPANION_WORKSPACE=str(self.companion),
                               COMPANION_ENGINE=str(paths.ENGINE), CHAT_TURN_DIR=str(directory))
            if mode == "operate":
                if self.session:
                    environment["COMPANION_MAIN_SESSION"] = self.session
                # `exec` keeps the shell PID, so CHAT_TURN_PID is the agent PID that simulators.sh locks with.
                command = ["/bin/bash", "-c", 'export CHAT_TURN_PID=$$; exec "$@"', "side-chat", *command]
                command = sandbox.protect_repository_writes(command, self.repositories)
            else:
                for name in ("CHAT_TURN_PID", "COMPANION_MAIN_SESSION"):
                    environment.pop(name, None)
            fd = self.turn["fd"]
            activity = files.enter_context(chat_storage.regular_file(fd, "activity.txt", "ab+"))
            stdout = activity if stage else files.enter_context(chat_storage.regular_file(fd, output.name, "wb"))
            with self.guard:
                if self.stopping:
                    raise TurnStopped()
                with chat_storage.directory(directory) as current:
                    if not os.path.samestat(os.fstat(fd), os.fstat(current)):
                        raise ValueError("Chat turn storage moved before launch.")
                process = self.process = subprocess.Popen(command, cwd="/" if mode == "ask" and neutral_cwd else self.companion,
                                                          env=environment, stdin=subprocess.DEVNULL, stdout=stdout,
                                                          stderr=activity, start_new_session=True)
                self.turn["processes"][process.pid] = process
            # Retain the exited leader's PID until cleanup; Stop still owns its group and shlock cannot reclaim its locks.
            status = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            with self.guard:
                self.process = None
            if stage:
                with chat_storage.directory(Path(stage)) as parent:
                    try:
                        text = chat_storage.read_text(parent, output.name)
                    except FileNotFoundError:
                        text = ""
                self.write_turn(output.name, text)
            return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status

    def summarize_if_needed(self, directory, question):
        summary, recent = self.history(question)
        if sum(len(m["text"]) for m in recent) <= HISTORY_LIMIT or len(recent) <= KEEP_RECENT:
            return
        older = recent[:-KEEP_RECENT]
        source = directory/"summary-input.md"
        self.write_turn(source.name, "Summarize this conversation so another agent can continue it. Keep decisions, findings with "
                          "their evidence paths, open questions and anything sent to the main session. Write only the summary.\n\n"
                          + (f"## Earlier summary\n{summary['text']}\n\n" if summary else "")
                          + "\n\n".join(f"### {m['role']} · {m['time']}\n{m['text']}" for m in older))
        result = directory/"summary.txt"
        if self.run(f"Read {source} and follow the instruction at its top.", directory, result) == 0:
            text = self.read_turn(result.name).strip()
            if self.turn["settings"][0] == "ask":
                text, _ = split_proposals(text)
            with self.guard:
                if text and not self.stopping:
                    self.append(dict(id=uuid.uuid4().hex[:10], role="summary", text=text, through=older[-1]["id"], time=now()))

    def history(self, question):
        """The latest summary and the messages after it, without the question being answered."""
        records = self.records()
        summary = next((r for r in reversed(records) if r["role"] == "summary"), None)
        start = next((i for i, r in enumerate(records) if summary and r["id"] == summary["through"]), -1) + 1
        return summary, [r for r in records[start:] if r["role"] in ("user", "assistant") and r["id"] != question]

    # Context

    def context(self, question, manifest):
        latest = question["text"]
        summary, recent = self.history(question["id"])
        ask = manifest["mode"] == "ask"
        sections = ["# Side chat context"]

        def include(name, content):
            if content:
                sections.append(content)
                manifest["sections"].append(name)

        include("Instructions", (ASK_INSTRUCTIONS if ask else OPERATE_INSTRUCTIONS).format(
            companion=self.companion, pack=" and ".join(map(str, self.workspace.pack_layers)) or "none",
            engine=paths.ENGINE, cli=paths.CLI, repositories=", ".join(map(str, self.workspace.repositories)) or "none configured",
            brief=self.brief, chat=self.directory, agent=self.workspace.main.get("agent") or "the main agent",
            session=self.session or "not bound"))
        if ask:
            guide = PAGE_GUIDE.read_bytes()
            manifest["pageGuideHash"] = hashlib.sha256(guide).hexdigest()
            include("Page guide", "## Page guide\n" + guide.decode("utf-8"))
        brief = self.brief
        try:
            with brief.open(encoding="utf-8", errors="replace") as stream:
                modified = os.fstat(stream.fileno()).st_mtime
                brief_text = stream.read().strip()
        except FileNotFoundError:
            modified, brief_text = None, ""
        manifest.update(briefPath=str(brief), briefMtime=modified_iso(modified))
        include("Main session brief", f"## Main session brief\nFrom {brief}"
                + (f", updated {manifest['briefMtime']}" if modified is not None else "") + "\n\n"
                + (brief_text or "The main session has not written a brief yet."))
        include("Changed since the brief", self.changes_since_brief(modified or 0, manifest))
        items = self.outbox()
        manifest["outboxCount"] = len(items)
        include("Outbox", self.outbox_decisions(items))
        include("Workspace", self.layout())
        include("Recent runs", self.recent_runs())
        include("Referenced evidence", self.references(latest, manifest))
        include("Conversation so far", "## Conversation so far")
        if summary:
            include("Summary of earlier messages", f"### Summary of earlier messages\n{summary['text']}")
        sections.append("\n\n".join(f"### {m['role']} · {m['time']}\n{m['text']}" for m in recent) or "This is the first message.")
        include("Latest user message", f"## Latest user message\n{latest}")
        return "\n\n".join(sections)

    def changes_since_brief(self, since, manifest):
        """Files and engine commits newer than the brief, so a stale brief cannot pass for current."""
        files = set()
        for root in dict.fromkeys([self.companion, *self.workspace.pack_layers]):
            for path in root.rglob("*"):
                relative = path.relative_to(root)
                if (root == self.companion and relative.parts[0] in UNREPORTED) or "__pycache__" in relative.parts \
                        or path.resolve() == self.brief or not path.is_file():
                    continue
                modified = path.stat().st_mtime
                if modified > since:
                    files.add((modified, path))
        newest = sorted(files, reverse=True)[:CHANGED_LIMIT]
        manifest["changedFiles"] = [str(path) for _, path in newest]
        lines = []
        if newest:
            lines.append("Workspace and pack files changed after the brief (newest first):")
            lines += [f"- {path} · {modified_iso(modified)}" for modified, path in newest]
            if len(files) > CHANGED_LIMIT:
                lines.append(f"- and {len(files) - CHANGED_LIMIT} more")
        if (paths.ROOT/".git").exists():
            after = modified_iso(since) if since else "1970-01-01"
            try:
                commits = git(paths.ROOT, "--no-pager", "log", "--no-notes", "--no-show-signature", "--no-patch",
                              f"--since={after}", "--format=%h %ad %s", "--date=format:%m-%d %H:%M",
                              env=sandbox.read_only_git_env()).strip()
            except (OSError, subprocess.CalledProcessError):
                commits = ""
            if commits:
                lines.append(f"Engine commits after the brief ({paths.ROOT}):\n" + "\n".join("- " + c for c in commits.splitlines()[:CHANGED_LIMIT]))
        if not lines:
            return ""
        return ("## Changed since the brief\nWhere the brief and these files disagree, the files are current. "
                "Read the ones that matter for the question.\n" + "\n".join(lines))

    @staticmethod
    def outbox_decisions(items):
        if not items:
            return ""
        lines = ["## Outbox to the main session (oldest first)",
                 "The main session records each decision with a reason. Take the reasons into account; do not resend rejected items."]
        for item in items:
            lines.append(f"- {item['id']} · {item['kind']} · {item['state']} · {item['title']}")
            lines += [f"  - {h['state']} {h.get('time', '')}: {h['note']}" for h in item["history"] if h.get("note")]
        return "\n".join(lines)

    def layout(self):
        entries = sorted(p.name + ("/" if p.is_dir() else "") for p in self.companion.iterdir() if not p.name.startswith("."))
        pack = self.workspace.pack
        lines = [f"## Workspace\nDirectory: {self.companion}", "Top level: " + ", ".join(entries),
                 f"Pack: {pack}" + (" (" + ", ".join(sorted(p.name for p in pack.iterdir() if not p.name.startswith("."))) + ")"
                                    if pack and pack.is_dir() else ""),
                 f"Engine: {paths.ENGINE}", COMPANION_GUIDE]
        catalog = self.workspace.catalog
        if catalog.is_file():
            plan = json.loads(catalog.read_text())
            lines.append(f"Suite: {plan.get('title', '')}")
            lines.append("Cases (ID · method · basis · title):")
            lines += [f"- {key} · {case.get('method', '')} · {case.get('basis', '')} · {case.get('title', '')}"
                      for key, case in plan.get("cases", {}).items()]
        return "\n".join(lines)

    # Evidence named in answers

    def evidence_for(self, record):
        if record.get("role") != "assistant" or not record.get("text"):
            return {}
        if "evidence" in record:
            return record["evidence"]
        if record["id"] not in self.evidence_cache:
            question = next((r["text"] for r in self.records() if r["id"] == record.get("replyTo")), "")
            self.evidence_cache[record["id"]] = self.find_evidence(record["text"], question, record.get("time"))
        return self.evidence_cache[record["id"]]

    def find_evidence(self, answer, question="", time=None):
        """Evidence files named in code spans of an answer, mapped to their page addresses."""
        folders = self.run_folders()
        by_name = {p.name: p for p in folders}
        text = question + "\n" + answer
        named = [name for name, _, _ in REFERENCE.findall(text) if name in by_name] + [p.name for p in folders if p.name in text]
        moment = datetime.fromisoformat(time).timestamp() if time else None
        earlier = [p.name for p in folders if moment is None or run_started(p) <= moment][:EVIDENCE_RUNS]
        found = {}
        for token in dict.fromkeys(CODE_SPAN.findall(answer)):
            name = token.strip()
            if Path(name).suffix.lower() not in EVIDENCE_SUFFIXES:
                continue
            parts = Path(name).parts
            if "runs" in parts:
                index = parts.index("runs")
                if len(parts) == index + 3 and parts[index + 1] in by_name and is_evidence(by_name[parts[index + 1]]/parts[index + 2]):
                    found[token] = f"/evidence/{parts[index + 1]}/{parts[index + 2]}"
                continue
            if "/" in name:
                continue
            candidates = named if name in RUN_FILES else list(dict.fromkeys(named + earlier))
            run = next((r for r in candidates if is_evidence(by_name[r]/name)), None)
            if run:
                found[token] = f"/evidence/{run}/{name}"
        return found

    def run_folders(self):
        root = self.workspace.runs
        if not root.is_dir() or root.is_symlink():
            return []
        return sorted((p for p in root.iterdir() if not p.name.startswith(".") and p.is_dir() and not p.is_symlink()),
                      key=run_started, reverse=True)

    def recent_runs(self, limit=8):
        runs = self.run_folders()[:limit]
        if not runs:
            return ""
        lines = ["## Recent runs (newest first)"]
        for run in runs:
            results = [e for e in events(run) if e.get("kind") == "result"]
            lines.append(f"- {run.name}: " + ("; ".join(f"{e['case']} {e['status']} at {e.get('step') or '-'}: {e.get('detail', '')[:160]}"
                                                        for e in results) or "no verdict recorded"))
        return "\n".join(lines)

    def references(self, latest, manifest):
        parts = []
        folders = {p.name: p for p in self.run_folders()}
        for run_name, case, step in dict.fromkeys(REFERENCE.findall(latest)):
            run = folders.get(run_name)
            if not run:
                continue
            snapshot = run/"catalog.snapshot.json"
            definition_source = "Historical catalog snapshot" if is_evidence(snapshot) else "Current catalog (not historical)"
            catalog = snapshot if is_evidence(snapshot) else self.workspace.catalog
            plan = redact_catalog_input(json.loads(catalog.read_text())) if catalog.is_file() else {}
            definition = plan.get("cases", {}).get(case, {})
            steps = [s for s in definition.get("steps", []) if not step or s.get("id") == step]
            rows = [e for e in events(run) if e.get("case") == case and (not step or e.get("step") in (step, ""))]
            files = sorted(p.name for p in run.iterdir() if p.name.startswith(case) and is_evidence(p))
            manifest["references"].append(dict(run=run_name, case=case, step=step or None))
            parts.append(f"### Reference: run {run_name} · case {case}" + (f" · step {step}" if step else "") + "\n"
                         + f"Run folder: {run}\n"
                         + f"{definition_source}:\n```json\n" + json.dumps(steps or definition, ensure_ascii=False, indent=1)[:6000] + "\n```\n"
                         + "Recorded events:\n```\n" + "\n".join(json.dumps(e, ensure_ascii=False)[:400] for e in rows[-80:]) + "\n```\n"
                         + "Evidence files: " + (", ".join(files) or "none"))
        return "## Referenced evidence\n" + "\n\n".join(parts) if parts else ""

    def companion_files(self):
        """Workspace and pack files with their modification times, to report what a turn changed."""
        found = {}
        roots = [self.companion] + ([self.workspace.pack] if self.workspace.pack and self.workspace.pack.is_dir() else [])
        for root in roots:
            for path in root.rglob("*"):
                relative = path.relative_to(root)
                if ((root == self.companion and relative.parts[0] in UNREPORTED) or "__pycache__" in relative.parts
                        or path.resolve() == self.brief or not path.is_file()):
                    continue
                stat = path.stat()
                found[str(path)] = (stat.st_mtime_ns, stat.st_size)
        return found


ASK_INSTRUCTIONS = """## Instructions · Ask (read-only)
You answer questions about the companion page (use the Page guide), test cases, runs, steps, and their evidence.
Read the brief, current catalog and relevant evidence or project code ({repositories}). Distinguish recorded evidence
from the current catalog and from assumptions. Put evidence file names in backticks for page links. Answer in the
language of the latest message, in concise Markdown. The main session owns the brief and work in the repositories.

If a companion script or catalog should change, explain why and offer a proposal for the person to review in the page.
Put all proposed changes in exactly one fenced block, with each `content` string containing the complete new file
(no diff or partial hunk). Use canonical workspace-relative paths: only `pack/…` (feature pack) and `catalog.json`
(catalog changes require additional confirmation). Do not propose app-pack, engine, repository, brief or chat changes.
The proposal does not change a file until the person applies it in the page.

```companion-proposals
{{"summary":"What this changes","changes":[{{"path":"pack/probe.py","reason":"Why it is needed","content":"# complete file content\\n"}}]}}
```"""

OPERATE_INSTRUCTIONS = """## Instructions
You answer questions about this workspace: its test cases, runs, steps and evidence, and the project code behind them. The user may ask why a step did not pass, what the evidence shows, or ask you to look at the target apps.

- Base every claim on evidence you read: run events, logs, screenshots, accessibility trees, the catalog, scripts or project code. Name the files in backticks; the page turns evidence file names into links. Say plainly when something is an assumption.
- When asked why a step did not pass, say whether the cause is the app's code, the pack's or engine's scripts or driver, the case definition, or the runtime environment, and why.
- Always reply in the language the latest user message is written in, even though this context is in English. Keep answers short. Markdown is rendered.

### What you may change
- Read anything, including the project repositories: {repositories}.
- Never write to the project repositories or to the engine ({engine}): no edits, new files, commits, checkouts, worktrees or stashes. Send such changes to the main session through the outbox instead. Local agent processes are denied writes to protected repositories. Changes detected during the turn are reported without reverting them.
- Edit the workspace ({companion}), such as catalog.json, and the pack ({pack}). Leave runs/ as recorded evidence, and do not edit {brief} or {chat}. The main session is told which files you changed.

### Constructing a scenario
- A request to test a feature includes deriving its cases and preparing their prerequisites, not just writing instructions for the person. Inspect the feature's sources, fixtures and current catalog. Keep approved goals and assertions fixed; do not label a case automated if its key actions or assertions are only prose.
- Separate an attachment/build failure (read the driver log and the linked xcresult) from a missing fixture and a wrong foreground page. Use isolated test data. For setup inside the app, inspect the foreground tree and screenshot, identify the next safe navigation control from evidence, take one action through the target wrapper, then inspect again. Stop on ambiguous or destructive choices, permission prompts and other people's active work. Do not generically click OK or dismiss every sheet.
- Record discovered routes in the catalog's setup readiness or an app pack procedure (see {engine}/../references/catalog.md and {engine}/../references/packs.md). Verify from a non-goal starting screen, then attempt one case before the batch. If the case has only a wait for the destination, construct the path instead of asking the person to open it. A missing build, consent or fixture you are not authorized to create goes to the main session with the exact failure and evidence.

### Targets (Simulators and macOS)
- Run every target command through `{engine}/chat/simulators.sh <command> [args...]`. It takes the target locks for the rest of this turn and attaches the UI drivers. Exit status 3: a run is using the targets, so tell the user instead of waiting. Exit status 4: a simulator is shut down. Exit status 5: the drivers are still attaching; wait about a minute and run the same command again.
- Boot shut-down simulators only when the user asks for it in this conversation, with `{engine}/chat/simulators.sh --boot`, and tell them the apps start fresh. Never boot them on your own initiative.
- Never run `restart-drivers.sh`, `ready-drivers.sh`, `xcodebuild` or `simctl boot|shutdown` directly: interrupting them shuts the simulators down.
- Driver: `{engine}/drive.sh <side> '<json>'`, actions activate, tap, doubleTap, rightClick, longPress, reveal, swipe, scroll, drag, exists, tree, screenshot, crown, type, key. Screenshots: `{engine}/shot.sh <side> <file.png>`.
- Ask the user before you reinstall or terminate an app, or end anything in progress in an app.

### Sending work to the main session
The main session ({agent}, session {session}) owns the project repositories, sandboxes, builds and installs. When a conclusion needs it, such as a code change, added logging, a rebuild or a product decision, add an outbox item and tell the user you did:
`{cli} outbox add --kind repo-change|finding|question --title "<short>" --body "<what and why, with file paths>" [--evidence <paths>]`
The user approves or rejects it in the main session, which records a reason you can read in the outbox section. Do not mark items yourself."""

COMPANION_GUIDE = """- catalog.json: the cases and their steps. companion.json: the workspace's settings.
- runs/<run>/: one folder per run. events.jsonl is the timeline (kinds: run, plan, case, step, observed, image, result, end); report.md has the verdicts; PNG files are screenshots; the other files are logs and proofs saved by procedures.
- The pack holds this project's probes (probe.py), procedures (step.py) and app facts. The engine holds the generic runner (flow_runner.py), viewer, UI driver and these chat scripts.
- Verdicts: PASS, every declared check matched. FAIL, a check observed the wrong outcome. BLOCKED, a prerequisite or action could not be completed, so the outcome is unknown. UNVERIFIED, the remaining question needs a person to review the evidence. NOT_RUN, the run stopped before the case."""


def git(repository, *args, env=None):
    return subprocess.run(["git", "-C", str(repository), *args], env=env, capture_output=True, text=True, check=True).stdout


def is_evidence(path):
    return path.is_file() and not path.is_symlink()


def events(run):
    path = run/"events.jsonl"
    if not is_evidence(path):
        return []
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            found.append(redact_driver_event(json.loads(line)))
        except ValueError:
            continue  # The runner may still be writing the last line.
    return found


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def last_line(text):
    return next((line for line in reversed(text.splitlines()) if line.strip()), "")


def modified_iso(mtime):
    return datetime.fromtimestamp(mtime).astimezone().isoformat() if mtime is not None else None


def stamp(path):
    try:
        return modified_iso(path.stat().st_mtime)
    except FileNotFoundError:
        return None


def signal_groups(pids, sig):
    for pid in pids:
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            # macOS reports EPERM for a process group containing only an unreaped leader.
            pass


def manifest_text(manifest):
    return json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
