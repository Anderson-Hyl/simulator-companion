"""Side chat: one conversation about a workspace, answered by any non-interactive agent CLI.

Each turn starts a new CLI process that reads one context file: the brief the main session
wrote, what changed since that brief, the workspace's layout and recent evidence, the outbox with the
main session's decisions, and the conversation so far. No CLI session feature is used, so one command
template per CLI is the whole adapter. The workspace's companion.json holds that template under
"chat" and the main session under "main".

The process is not sandboxed: `sandbox-exec` also cuts it off from the simulators (setuid `ps`
is refused and CoreSimulator reports the devices as not booted). The repositories are compared
before and after every turn instead, and any change goes to the main session as a warning.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import uuid

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import handoff  # noqa: E402
import paths  # noqa: E402
import simulator_lock  # noqa: E402
from workspace import Workspace, run_started  # noqa: E402

# Characters of conversation sent with each turn before older messages are summarized.
HISTORY_LIMIT = 60_000
KEEP_RECENT = 6
MESSAGE_LIMIT = 16_000
# Folders whose changes are evidence or chat state, not companion edits worth reporting.
UNREPORTED = {"runs", ".chat", ".fixtures", "__pycache__", ".git", ".server.json", ".server.log"}
REFERENCE = re.compile(r"\[run (\S+) · case (\S+)(?: · step (\S+))?\]")
CODE_SPAN = re.compile(r"`([^`\n]{1,300})`")
# Files a run folder holds that the page can show: screenshots, logs, proofs and trees.
EVIDENCE_SUFFIXES = {".png", ".txt", ".log", ".json", ".md"}
# Files every run folder has; a bare mention cannot say which run it means.
RUN_FILES = {"runner.log", "report.md", "events.jsonl", "events.en.jsonl"}
# How many earlier runs a bare file name is looked up in.
EVIDENCE_RUNS = 20
CHANGED_LIMIT = 40
PROMPT = ("You are the side chat of a simulator test companion. First read {context}: it holds your "
          "instructions, the context and the conversation. Then answer the latest user message at its end, "
          "in the language that message is written in.")


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class SideChat:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.workspace = Workspace(self.root)
        if not self.workspace.chat.get("command"):
            raise ValueError("companion.json needs chat.command.")
        self.loaded = self.workspace.config_path.stat().st_mtime_ns
        self.directory = self.workspace.chat_directory
        self.transcript = self.directory/"messages.jsonl"
        self.guard = threading.Lock()
        self.process = None
        self.turn = None
        self.stopping = False
        self.evidence_cache = {}

    def refresh(self):
        """Reread companion.json when it changed, for example after `companion bind`."""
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
    def agent(self):
        return self.workspace.chat.get("agent") or self.workspace.main.get("agent") or "Agent"

    @property
    def repositories(self):
        """The project repositories plus the engine itself: the side chat may change neither."""
        found = list(self.workspace.repositories)
        if (paths.ROOT/".git").exists() and paths.ROOT not in found:
            found.append(paths.ROOT)
        return found

    def outbox(self):
        return handoff.items(self.session) if self.session else []

    # Transcript

    def records(self):
        if not self.transcript.is_file():
            return []
        return [json.loads(line) for line in self.transcript.read_text(encoding="utf-8").splitlines() if line]

    def append(self, record):
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def state(self):
        self.refresh()
        records = self.records()
        outbox = self.outbox()
        sent = {item.get("chatMessage"): item["state"] for item in outbox}
        messages = [dict(r, sent=sent.get(r["id"]), evidence=self.evidence_for(r)) for r in records]
        turn = self.turn
        if turn:
            messages.append(dict(id=turn["id"], role="assistant", state="running", time=turn["time"],
                                 text=read(turn["dir"]/"answer.txt"), activity=last_line(turn["dir"]/"activity.txt")))
        owner = simulator_lock.owner()
        holder = "chat" if owner and turn and owner == turn.get("pid") else "run" if owner else ""
        main = dict(agent=self.workspace.main.get("agent", ""), session=self.session or "",
                    seen=handoff.last_seen(self.session) if self.session else None)
        return dict(configured=True, agent=self.agent, busy=bool(turn), messages=messages, main=main,
                    outbox=[{k: i.get(k) for k in ("id", "kind", "title", "state", "source", "time", "chatMessage", "history")}
                            for i in outbox],
                    simulators=holder)

    def owns_lock(self, pid):
        turn = self.turn
        return bool(turn and pid == turn.get("pid"))

    # Actions from the page

    def ask(self, text):
        if not isinstance(text, str) or not text.strip() or len(text) > MESSAGE_LIMIT:
            raise ValueError(f"Write a message of at most {MESSAGE_LIMIT} characters.")
        with self.guard:
            if self.turn:
                raise RuntimeError("The side chat is still answering.")
            question = dict(id=uuid.uuid4().hex[:10], role="user", text=text.strip(), time=now())
            self.append(question)
            answer = uuid.uuid4().hex[:10]
            directory = self.directory/"turns"/answer
            directory.mkdir(parents=True)
            self.turn = dict(id=answer, dir=directory, time=now(), pid=None)
            self.stopping = False
        threading.Thread(target=self.answer, args=(question, directory), daemon=True).start()
        return answer

    def stop(self):
        with self.guard:
            if not self.process:
                raise RuntimeError("The side chat is not answering.")
            self.stopping = True
            os.killpg(self.process.pid, signal.SIGTERM)

    def send(self, message):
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
        self.refresh()
        before = self.companion_files()
        repositories = {repository: repository_state(repository) for repository in self.repositories}
        state, text = "failed", ""
        try:
            self.summarize_if_needed(directory, question["id"])
            context = directory/"context.md"
            context.write_text(self.context(question), encoding="utf-8")
            code = self.run(PROMPT.format(context=context), directory, directory/"answer.txt")
            text = read(directory/"answer.txt").strip()
            state = "stopped" if self.stopping else "done" if code == 0 else "failed"
            if state == "failed" and not text:
                text = "The agent CLI exited with status %d.\n%s" % (code, tail(directory/"activity.txt", 12))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            text = f"The side chat could not run: {error}"
        finally:
            changed_repositories = self.report_repository_changes(repositories, question, directory)
            record = dict(id=directory.name, role="assistant", text=text, state=state, time=now(), replyTo=question["id"],
                          **({"repositoryChanges": changed_repositories} if changed_repositories else {}))
            record["evidence"] = self.find_evidence(text, question["text"])
            self.append(record)
            pid = self.turn.get("pid") if self.turn else None
            if pid and simulator_lock.owner() is None and read(simulator_lock.path()).strip() == str(pid):
                simulator_lock.path().unlink(missing_ok=True)
            with self.guard:
                self.turn, self.process = None, None
        changed = sorted(set(before.items()) ^ set(self.companion_files().items()))
        if changed and self.session:
            files = sorted({path for path, _ in changed})
            handoff.add(self.session, "companion-change", f"Side chat changed {len(files)} companion file(s)",
                        "Changed during the answer to: " + question["text"][:300] + "\n\nFiles:\n" + "\n".join(files),
                        evidence=files, source="auto", chat_message=directory.name, companion=self.companion)

    def report_repository_changes(self, before, question, directory):
        """Files in the repositories that changed during the turn, also sent to the main session."""
        changes = {}
        for repository, earlier in before.items():
            later = repository_state(repository)
            files = sorted({path for path in earlier["files"].keys() | later["files"].keys()
                            if earlier["files"].get(path) != later["files"].get(path)})
            moved = earlier["head"] != later["head"]
            if not files and not moved:
                continue
            changes[str(repository)] = files
            diff = directory/f"repository-diff-{repository.name}.txt"
            diff.write_text(git(repository, "diff", "HEAD", "--", *files) if files else "", encoding="utf-8")
            body = (f"Repository {repository} changed while the side chat answered: " + question["text"][:300] + "\n\n"
                    + (f"HEAD moved from {earlier['head']} to {later['head']}.\n" if moved else "")
                    + ("Files:\n" + "\n".join(files) + "\n" if files else "")
                    + f"\nThe side chat must not write to the repository. Decide whether to keep or revert these changes. Diff: {diff}")
            if self.session:
                handoff.add(self.session, "repository-changed", "Side chat changed the repository",
                            body, evidence=[str(diff)], source="auto", chat_message=directory.name, companion=self.companion)
        return changes

    def run(self, prompt, directory, output):
        template = [str(part) for part in self.workspace.chat["command"]]
        command = [prompt if part == "{prompt}" else part for part in template]
        if "{prompt}" not in template:
            command.append(prompt)
        environment = dict(os.environ, COMPANION_WORKSPACE=str(self.companion), COMPANION_ENGINE=str(paths.ENGINE),
                           CHAT_TURN_DIR=str(directory))
        if self.session:
            environment["COMPANION_MAIN_SESSION"] = self.session
        # `exec` keeps the shell's PID, so CHAT_TURN_PID is the agent process that simulators.sh locks with.
        wrapper = ["/bin/bash", "-c", 'export CHAT_TURN_PID=$$; exec "$@"', "side-chat", *command]
        with output.open("wb") as stdout, (directory/"activity.txt").open("ab") as stderr:
            with self.guard:
                self.process = subprocess.Popen(wrapper, cwd=self.companion, env=environment, stdin=subprocess.DEVNULL,
                                                stdout=stdout, stderr=stderr, start_new_session=True)
                if self.turn:
                    self.turn["pid"] = self.process.pid
            return self.process.wait()

    def summarize_if_needed(self, directory, question):
        summary, recent = self.history(question)
        if sum(len(m["text"]) for m in recent) <= HISTORY_LIMIT or len(recent) <= KEEP_RECENT:
            return
        older = recent[:-KEEP_RECENT]
        source = directory/"summary-input.md"
        source.write_text("Summarize this conversation so another agent can continue it. Keep decisions, findings with "
                          "their evidence paths, open questions and anything sent to the main session. Write only the summary.\n\n"
                          + (f"## Earlier summary\n{summary['text']}\n\n" if summary else "")
                          + "\n\n".join(f"### {m['role']} · {m['time']}\n{m['text']}" for m in older), encoding="utf-8")
        result = directory/"summary.txt"
        if self.run(f"Read {source} and follow the instruction at its top.", directory, result) == 0 and read(result).strip():
            self.append(dict(id=uuid.uuid4().hex[:10], role="summary", text=read(result).strip(), through=older[-1]["id"], time=now()))

    def history(self, question):
        """The latest summary and the messages after it, without the question being answered."""
        records = self.records()
        summary = next((r for r in reversed(records) if r["role"] == "summary"), None)
        start = next((i for i, r in enumerate(records) if summary and r["id"] == summary["through"]), -1) + 1
        return summary, [r for r in records[start:] if r["role"] in ("user", "assistant") and r["id"] != question]

    # Context

    def context(self, question):
        latest = question["text"]
        summary, recent = self.history(question["id"])
        pack = self.workspace.pack
        sections = [
            "# Side chat context",
            INSTRUCTIONS.format(companion=self.companion, pack=pack or "none", engine=paths.ENGINE, cli=paths.CLI,
                                repositories=", ".join(map(str, self.workspace.repositories)) or "none configured",
                                brief=self.brief, chat=self.directory, agent=self.workspace.main.get("agent") or "the main agent",
                                session=self.session or "not bound"),
            f"## Main session brief\nFrom {self.brief}" + (f", updated {stamp(self.brief)}" if self.brief.is_file() else "") + "\n\n"
            + (read(self.brief).strip() or "The main session has not written a brief yet."),
            self.changes_since_brief(),
            self.outbox_decisions(),
            self.layout(),
            self.recent_runs(),
            self.references(latest),
            "## Conversation so far",
            (f"### Summary of earlier messages\n{summary['text']}" if summary else ""),
            "\n\n".join(f"### {m['role']} · {m['time']}\n{m['text']}" for m in recent) or "This is the first message.",
            f"## Latest user message\n{latest}",
        ]
        return "\n\n".join(s for s in sections if s)

    def changes_since_brief(self):
        """Files and engine commits newer than the brief, so a stale brief cannot pass for current."""
        since = self.brief.stat().st_mtime if self.brief.is_file() else 0
        files = []
        roots = [self.companion] + ([self.workspace.pack] if self.workspace.pack and self.workspace.pack.is_dir() else [])
        for root in roots:
            for path in root.rglob("*"):
                relative = path.relative_to(root)
                if (root == self.companion and relative.parts[0] in UNREPORTED) or "__pycache__" in relative.parts \
                        or path.resolve() == self.brief or not path.is_file():
                    continue
                modified = path.stat().st_mtime
                if modified > since:
                    files.append((modified, path))
        files.sort(reverse=True)
        lines = []
        if files:
            lines.append("Workspace and pack files changed after the brief (newest first):")
            lines += [f"- {path} · {datetime.fromtimestamp(modified).astimezone().isoformat(timespec='minutes')}"
                      for modified, path in files[:CHANGED_LIMIT]]
            if len(files) > CHANGED_LIMIT:
                lines.append(f"- and {len(files) - CHANGED_LIMIT} more")
        if (paths.ROOT/".git").exists():
            after = datetime.fromtimestamp(since).astimezone().isoformat() if since else "1970-01-01"
            try:
                commits = git(paths.ROOT, "log", f"--since={after}", "--format=%h %ad %s", "--date=format:%m-%d %H:%M").strip()
                uncommitted = git(paths.ROOT, "status", "--porcelain").strip()
            except (OSError, subprocess.CalledProcessError):
                commits = uncommitted = ""
            if commits:
                lines.append(f"Engine commits after the brief ({paths.ROOT}):\n" + "\n".join("- " + c for c in commits.splitlines()[:CHANGED_LIMIT]))
            if uncommitted:
                lines.append("Uncommitted engine changes:\n" + "\n".join("- " + c for c in uncommitted.splitlines()[:CHANGED_LIMIT]))
        if not lines:
            return ""
        return ("## Changed since the brief\nWhere the brief and these files disagree, the files are current. "
                "Read the ones that matter for the question.\n" + "\n".join(lines))

    def outbox_decisions(self):
        items = self.outbox()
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
            # Answers recorded before evidence links existed; the question is the record it replies to.
            question = next((r["text"] for r in self.records() if r["id"] == record.get("replyTo")), "")
            self.evidence_cache[record["id"]] = self.find_evidence(record["text"], question, record.get("time"))
        return self.evidence_cache[record["id"]]

    def find_evidence(self, answer, question="", time=None):
        """Evidence files named in code spans of an answer, mapped to their page addresses.

        A path inside runs/ maps to that run. A bare file name is looked up first in the runs the question or
        answer names (a [run · case · step] reference or a run folder's name), then in the runs that had started
        by the time of the answer, newest first. Names every run has, such as runner.log, link only to a named run.
        """
        root = self.workspace.runs
        if not root.is_dir():
            return {}
        folders = sorted((p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")), key=run_started, reverse=True)
        text = question + "\n" + answer
        named = [name for name, _, _ in REFERENCE.findall(text)] + [p.name for p in folders if p.name in text]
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
                if len(parts) == index + 3 and (root/parts[index + 1]/parts[index + 2]).is_file():
                    found[token] = f"/evidence/{parts[index + 1]}/{parts[index + 2]}"
                continue
            if "/" in name:
                continue
            candidates = named if name in RUN_FILES else list(dict.fromkeys(named + earlier))
            run = next((r for r in candidates if (root/r/name).is_file()), None)
            if run:
                found[token] = f"/evidence/{run}/{name}"
        return found

    def recent_runs(self, limit=8):
        root = self.workspace.runs
        if not root.is_dir():
            return ""
        runs = sorted((p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                      key=run_started, reverse=True)[:limit]
        lines = ["## Recent runs (newest first)"]
        for run in runs:
            results = [e for e in events(run) if e.get("kind") == "result"]
            lines.append(f"- {run.name}: " + ("; ".join(f"{e['case']} {e['status']} at {e.get('step') or '-'}: {e.get('detail', '')[:160]}"
                                                        for e in results) or "no verdict recorded"))
        return "\n".join(lines)

    def references(self, latest):
        parts = []
        catalog = self.workspace.catalog
        plan = json.loads(catalog.read_text()) if catalog.is_file() else {}
        for run_name, case, step in dict.fromkeys(REFERENCE.findall(latest)):
            run = self.workspace.runs/run_name
            definition = plan.get("cases", {}).get(case, {})
            steps = [s for s in definition.get("steps", []) if not step or s.get("id") == step]
            rows = [e for e in events(run) if e.get("case") == case and (not step or e.get("step") in (step, ""))]
            files = sorted(p.name for p in run.glob(f"{case}*")) if run.is_dir() else []
            parts.append(f"### Reference: run {run_name} · case {case}" + (f" · step {step}" if step else "") + "\n"
                         + f"Run folder: {run}\n"
                         + "Step definition:\n```json\n" + json.dumps(steps or definition, ensure_ascii=False, indent=1)[:6000] + "\n```\n"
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


INSTRUCTIONS = """## Instructions
You answer questions about this workspace: its test cases, runs, steps and evidence, and the project code behind them. The user may ask why a step did not pass, what the evidence shows, or ask you to look at the simulators.

- Base every claim on evidence you read: run events, logs, screenshots, accessibility trees, the catalog, scripts or project code. Name the files in backticks; the page turns evidence file names into links. Say plainly when something is an assumption.
- When asked why a step did not pass, say whether the cause is the app's code, the pack's or engine's scripts or driver, the case definition, or the simulator environment, and why.
- Always reply in the language the latest user message is written in, even though this context is in English. Keep answers short. Markdown is rendered.

### What you may change
- Read anything, including the project repositories: {repositories}.
- Never write to the project repositories or to the engine ({engine}): no edits, new files, commits, checkouts or stashes. Send such changes to the main session through the outbox instead. Every turn compares them before and after, and a change is reported to the main session as a warning.
- Edit the workspace ({companion}), such as catalog.json, and the pack ({pack}). Leave runs/ as recorded evidence, and do not edit {brief} or {chat}. The main session is told which files you changed.

### Simulators
- Run every simulator command through `{engine}/chat/simulators.sh <command> [args...]`. It takes the run lock for the rest of this turn and attaches the UI drivers. Exit status 3: a run is using the simulators, so tell the user instead of waiting. Exit status 4: a simulator is shut down. Exit status 5: the drivers are still attaching; wait about a minute and run the same command again.
- Boot shut-down simulators only when the user asks for it in this conversation, with `{engine}/chat/simulators.sh --boot`, and tell them the apps start fresh. Never boot them on your own initiative.
- Never run `restart-drivers.sh`, `ready-drivers.sh`, `xcodebuild` or `simctl boot|shutdown` directly: interrupting them shuts the simulators down.
- Driver: `{engine}/drive.sh <side> '<json>'`, actions activate, tap, longPress, reveal, swipe, drag, exists, tree, screenshot, crown, type. Screenshots: `{engine}/shot.sh <side> <file.png>`.
- Ask the user before you reinstall or terminate an app, or end anything in progress in an app.

### Sending work to the main session
The main session ({agent}, session {session}) owns the project repositories, builds and installs. When a conclusion needs it, such as a code change, added logging, a rebuild or a product decision, add an outbox item and tell the user you did:
`{cli} outbox add --kind repo-change|finding|question --title "<short>" --body "<what and why, with file paths>" [--evidence <paths>]`
The user approves or rejects it in the main session, which records a reason you can read in the outbox section. Do not mark items yourself."""

COMPANION_GUIDE = """- catalog.json: the cases and their steps. companion.json: the workspace's settings.
- runs/<run>/: one folder per run. events.jsonl is the timeline (kinds: run, plan, case, step, observed, image, result, end); report.md has the verdicts; PNG files are screenshots; the other files are logs and proofs saved by procedures.
- The pack holds this project's probes (probe.py), procedures (step.py) and app facts. The engine holds the generic runner (flow_runner.py), viewer, UI driver and these chat scripts.
- Verdicts: PASS, every declared check matched. FAIL, a check observed the wrong outcome. BLOCKED, a prerequisite or action could not be completed, so the outcome is unknown. UNVERIFIED, the remaining question needs a person to review the evidence. NOT_RUN, the run stopped before the case."""


def git(repository, *args):
    return subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, check=True).stdout


def repository_state(repository):
    """HEAD plus a content hash of every changed or untracked file. Ignored files are not covered."""
    listing = git(repository, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    paths = []
    for entry in listing:
        if len(entry) > 3 and entry[2] == " ":
            paths.append(entry[3:])
    existing = [p for p in paths if (repository/p).is_file()]
    hashes = []
    if existing:
        hashes = subprocess.run(["git", "-C", str(repository), "hash-object", "--stdin-paths"], input="\n".join(existing),
                                capture_output=True, text=True, check=True).stdout.split()
    files = {path: None for path in paths}
    files.update(zip(existing, hashes))
    return dict(head=git(repository, "rev-parse", "HEAD").strip(), files=files)


def events(run):
    path = run/"events.jsonl"
    if not path.is_file():
        return []
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            continue  # The runner may still be writing the last line.
    return found


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def tail(path, count):
    return "\n".join(read(path).splitlines()[-count:])


def last_line(path):
    return next((line for line in reversed(read(path).splitlines()) if line.strip()), "")


def stamp(path):
    return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="minutes")
