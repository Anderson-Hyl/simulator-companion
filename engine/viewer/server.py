"""Serve one workspace's page: its cases, runs and evidence, the side chat, and the Run buttons."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from threading import Lock
from urllib.parse import unquote, urlsplit
import webbrowser

ASSETS = Path(__file__).resolve().parent
sys.path[:0] = [str(ASSETS.parent), str(ASSETS.parent/"chat")]
import paths  # noqa: E402
import run_summary  # noqa: E402
import simulator_lock  # noqa: E402
import targets as target_specs  # noqa: E402
from timeline import redact_catalog_input, redact_driver_event  # noqa: E402
from workspace import Workspace, RUNNER_LOCK, STOP_REQUEST, repair_decision, run_started, settle_repair  # noqa: E402
CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
STATIC = {"index.html": "text/html", "viewer.css": "text/css", "viewer.js": "text/javascript", "markdown.js": "text/javascript"}
RUNNER = [sys.executable, str(paths.ENGINE/"flow_runner.py")]
TEXT_EVIDENCE = {".txt", ".log", ".json", ".md"}


def direct_child(parent, name):
    if not name or name in {".", ".."} or Path(name).name != name:
        raise ValueError("Invalid path")
    path = parent / name
    if path.is_symlink():
        raise ValueError("Invalid link")
    return path


def runner_is_active(directory):
    """Check the launcher's inherited per-run lock, not a PID from historical evidence."""
    try:
        fd = os.open(directory/RUNNER_LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def request_run_action(directory, marker):
    try:
        fd = os.open(directory/marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return  # Repeated requests for the same run/step are idempotent.
    os.close(fd)


def load_events(directory):
    events = []
    with direct_child(directory, "events.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            if line.endswith("\n"):
                events.append(redact_driver_event(json.loads(line)))
    return events


class Archive:
    def __init__(self, workspace, *, defer_catalog=False, runtime_inputs=None):
        self.workspace = workspace
        self.root = workspace.runs
        self.environment = dict(paths.child_environment(), COMPANION_WORKSPACE=str(workspace.directory))
        self.runtime_inputs = runtime_inputs or {}
        self.catalog = {}
        self.catalog_stamp = None
        self.catalog_error = ""
        self.launch_lock = Lock()
        self.running = None
        self.case_index = {}
        self.chat = None
        self.spec = {"title": workspace.title, "ticket": "", "cases": {}}
        if not defer_catalog:
            self.load_catalog()

    def load_catalog(self):
        """Read the catalog again whenever it changed, so edits show without restarting the page."""
        path = self.workspace.catalog
        stamp = path.stat().st_mtime_ns if path.is_file() else None
        if stamp == self.catalog_stamp:
            return
        self.catalog_stamp = stamp
        if stamp is None:
            self.catalog, self.catalog_error = {}, "The workspace has no catalog.json yet."
            return
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
            listing = subprocess.run([*RUNNER, "--list"], capture_output=True, text=True, env=self.environment, timeout=30)
            if listing.returncode:
                raise ValueError(listing.stderr.strip().splitlines()[-1] if listing.stderr.strip() else "The catalog is invalid.")
            catalog = {}
            for line in listing.stdout.splitlines():
                key, title = line.split(maxsplit=1)
                if not CASE_ID.fullmatch(key) or key in catalog:
                    raise ValueError(f"Invalid case ID in the catalog: {key}")
                catalog[key] = title
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            # Keep the last good catalog on screen and say why the new one was not taken.
            self.catalog_error = f"catalog.json was not loaded: {error}"
            return
        self.spec, self.catalog, self.catalog_error = redact_catalog_input(spec), catalog, ""

    def _lock_owner(self):
        keys = simulator_lock.keys_for_workspace(self.workspace)
        return simulator_lock.owner(keys) or simulator_lock.owner(["default"])

    def is_busy(self):
        if self.running and self.running.poll() is None:
            return True
        # Headless pack hooks use their run directory, not the workspace's UI targets.
        if self.catalog and all(self.spec["cases"][key]["method"] == "headless" for key in self.catalog):
            return False
        return self._lock_owner() is not None

    def chat_holds_simulators(self):
        owner = self._lock_owner()
        return bool(owner and self.chat and self.chat.owns_lock(owner))

    def runs(self):
        items = [path for path in self.root.iterdir() if path.is_dir() and not path.is_symlink()
                 and any((path / name).is_file() for name in ("events.jsonl", "report.md", "runner.log"))]
        return [path.name for path in sorted(items, key=run_started, reverse=True)]

    def review_directory(self, run):
        reviews = direct_child(self.root, ".reviews")
        return direct_child(direct_child(reviews, "runs"), run) if run else direct_child(reviews, "manual")

    def reviewed_cases(self, run):
        directory = self.review_directory(run)
        reviewed = {}
        if directory.is_dir():
            for marker in directory.iterdir():
                if CASE_ID.fullmatch(marker.name) and not marker.is_symlink():
                    try:
                        reviewed[marker.name] = marker.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        pass  # Reopened from another tab.
        return reviewed

    def set_review(self, run, case, outcome):
        if not isinstance(run, str) or not isinstance(case, str) or not CASE_ID.fullmatch(case):
            raise ValueError("Invalid review selection.")
        if outcome not in ("reviewed", "passed", "failed", None):
            raise ValueError("Invalid review outcome.")
        if run:
            events = self.read(run)["events"]
            if not any(e["kind"] == "result" and e["case"] == case and e["status"] != "NOT_RUN" for e in events):
                raise ValueError("Wait for this case to finish before marking it done.")
        elif case not in self.spec["cases"] or run_summary.is_automated_case(self.spec["cases"][case]):
            raise ValueError("Select a completed run to mark this automated case done.")
        directory = self.review_directory(run)
        marker = direct_child(directory, case)
        if outcome is None:
            marker.unlink(missing_ok=True)
            return
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".review-", delete=False) as stream:
            stream.write(outcome)
        os.replace(stream.name, marker)

    def _active_run_name(self):
        for name in self.runs():
            if runner_is_active(direct_child(self.root, name)) and self.read(name)["state"] in {"Running", "Preparing"}:
                return name
        return None

    @contextmanager
    def _open_run_admission(self, flags):
        fd = os.open(self.workspace.directory/".run-admission.lock", flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Invalid workspace run admission file.")
            yield fd
        finally:
            # Do not unlock explicitly: a spawned runner still holds the same open file description.
            os.close(fd)

    @contextmanager
    def run_admission(self, busy_message):
        """Serialize mutations and launches across processes; the runner inherits this lock until exit."""
        with self._open_run_admission(os.O_RDWR | os.O_CREAT) as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError(busy_message) from None
            yield fd

    def run_admission_busy(self):
        """Probe an existing lock without creating it or waiting for a launcher."""
        try:
            with self._open_run_admission(os.O_RDONLY) as fd:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except (OSError, ValueError):
            pass  # Missing or invalid admission file does not prove a live launcher.
        return False

    def chat_run_active(self):
        return any(runner_is_active(direct_child(self.root, name)) for name in self.runs())

    def stop_run(self, run):
        """Let the runner the person saw cancel its own child and finish teardown."""
        with self.launch_lock:
            if not run or run != self._active_run_name():
                raise RuntimeError("That run is no longer in progress.")
            request_run_action(direct_child(self.root, run), STOP_REQUEST)
        return {"stopped": True, "run": run}

    def active_repair(self, name):
        """The agent repair the active run is waiting on, or None."""
        snapshot = self.read(name)
        if snapshot["state"] != "Running":
            return None
        repair = None
        for event in snapshot["events"]:
            stage = event.get("stage")
            if stage == "agent-repair-start":
                repair_id = event.get("repair")
                repair = (dict(run=name, id=repair_id, case=event.get("case"), step=event.get("step"),
                               agent=event.get("agent"), timeout=event.get("timeout"), started=event.get("time"))
                          if isinstance(repair_id, str) and re.fullmatch(r"[0-9a-f]{32}", repair_id) else None)
            elif stage == "agent-repair-end" or event.get("kind") == "end":
                repair = None
        if repair and repair_decision(direct_child(self.root, name), repair["id"]) == "closed":
            return None
        return repair

    def skip_repair(self, run, repair_id):
        """End only the repair the person saw; the run goes on and the step stays blocked."""
        with self.launch_lock:
            active = self.active_repair(run) if run and run == self._active_run_name() else None
            if not active or active["id"] != repair_id:
                raise RuntimeError("That agent repair is no longer in progress.")
            if settle_repair(direct_child(self.root, run), repair_id, "skip") != "skip":
                raise RuntimeError("That agent repair is no longer in progress.")
        return {"skipped": True, "run": run, "repair": repair_id}

    def listing(self):
        self.load_catalog()
        names = self.runs()
        latest = {}
        history = {}
        for name in names:
            directory = direct_child(self.root, name)
            source = next((direct_child(directory, f) for f in ("events.jsonl", "report.md")
                           if (directory / f).is_file()), None)
            if source is None:
                continue
            stamp = (source.name, source.stat().st_mtime_ns)
            cached = self.case_index.get(name)
            if cached and cached[0] == stamp:
                cases = cached[1]
            else:
                snapshot = self.read(name)
                events = snapshot["events"]
                cases = {e["case"]: None for e in events if e["kind"] == "plan"}
                cases.update({e["case"]: e["status"] for e in events if e["kind"] == "result"})
                if any(e["kind"] == "end" for e in events):
                    self.case_index[name] = (stamp, cases)
            done = self.reviewed_cases(name)
            for case, status in cases.items():
                attempts = history.setdefault(case, [])
                if len(attempts) < 8:
                    attempts.append(dict(run=name, status=status, review=done.get(case)))
            for case in cases.keys() - latest.keys():
                latest[case] = dict(run=name, status=cases[case], review=done.get(case))
        last = self.attempt(names[0]) if names else None
        try:
            parsed_targets = target_specs.parse_targets(self.spec.get("targets") or {})
            target_platforms = {side: spec.platform for side, spec in parsed_targets.items()}
        except ValueError:
            target_platforms = {}
        active_run = self._active_run_name()
        chat = Workspace(self.workspace.directory).chat
        return dict(runs=names, catalog=self.catalog, suite=self.spec, catalogError=self.catalog_error,
                    targetPlatforms=target_platforms,
                    busy=self.run_admission_busy() or self.is_busy() or bool(last and not last["terminal"]),
                    activeRun=active_run, stoppable=active_run is not None,
                    repairing=self.active_repair(active_run) if active_run else None,
                    repairAgent=(chat.get("agent") or "Configured agent") if chat.get("command") else None,
                    lastAttempt=last,
                    latest=latest, history=history, manualDone=self.reviewed_cases(""), chatHoldsSimulators=self.chat_holds_simulators())

    def attempt(self, name):
        snapshot = self.read(name)
        events = snapshot["events"]
        results = {e["case"]: e["status"] for e in events if e["kind"] == "result"}
        terminal = snapshot["state"] in {"Completed", "Interrupted", "Stopped", "Could not start"} or any(e["kind"] == "end" for e in events)
        return dict(name=name, state=snapshot["state"], terminal=terminal, results=results)

    def read(self, name):
        directory = direct_child(self.root, name)
        if not directory.is_dir():
            raise FileNotFoundError(name)
        modern = direct_child(directory, "events.jsonl").is_file()
        events = load_events(directory) if modern else []
        active = runner_is_active(directory)
        state = "Completed" if not modern else ("Preparing" if active else "Could not start")
        if modern:
            for event in events:
                if event["kind"] == "run":
                    state = "Running" if active else "Interrupted"
                elif event["kind"] == "end":
                    state = event["detail"]
            if state == "Interrupted" or any(e["kind"] == "end" for e in events):
                started = {e["case"] for e in events if e["kind"] == "case"}
                finished = {e["case"] for e in events if e["kind"] == "result"}
                for plan in [e for e in events if e["kind"] == "plan" and e["case"] not in finished]:
                    started_case = plan["case"] in started
                    events.append(dict(kind="result", case=plan["case"], step="", status="BLOCKED" if started_case else "NOT_RUN",
                                       detail="The runner exited before reporting a verdict." if started_case else "The case never started."))
        # A launcher may be waiting for the runner to open its event file.
        elif not events and (directory / "runner.log").exists():
            state = "Preparing" if active else "Could not start"
        reviewed = self.reviewed_cases(name)
        catalog_path = direct_child(directory, run_summary.CATALOG_SNAPSHOT)
        suite = redact_catalog_input(json.loads(catalog_path.read_text(encoding="utf-8"))) if catalog_path.is_file() else None
        has_report = (directory / "report.md").is_file()
        has_launcher = (directory / "runner.log").is_file()
        summary = run_summary.build_summary(
            events,
            run_name=name,
            directory=directory,
            suite=suite,
            reviewed=reviewed,
            state=state,
            launcher=has_launcher,
            report=has_report,
        )
        if suite is None:
            summary["context"]["catalogNotice"] = run_summary.NO_SNAPSHOT
        return dict(
            suite=suite, events=events,
            state=state,
            reviewed=reviewed,
            launcher=has_launcher,
            report=has_report,
            summary=summary,
        )

    def start(self, case=None, after_run=None, cases=None, *, agent_repair=False):
        """Start one case, the listed cases, or every automated case in a new run folder."""
        with self.launch_lock, self.run_admission("Another run or page action is using this workspace.") as admission:
            self.load_catalog()
            selected = list(cases) if cases else [case] if case is not None else list(self.catalog)
            if not self.catalog:
                raise ValueError(self.catalog_error or "This case has no automated runner.")
            if any(key not in self.catalog for key in selected):
                raise ValueError("This case has no automated runner.")
            if self.chat_holds_simulators():
                raise RuntimeError("The side chat is using the simulators. Wait for its answer or stop it.")
            if self.is_busy():
                raise RuntimeError("Another run is using the simulators.")
            names = self.runs()
            last = names[0] if names else ""
            if after_run is not None and after_run != last:
                raise RuntimeError("A newer attempt exists. Check its result before starting again.")
            if last and not self.attempt(last)["terminal"]:
                raise RuntimeError("Waiting for the previous run to finish reporting.")
            label = case or ("-".join(selected) if cases and len(selected) <= 3 else f"{len(selected)}-cases" if cases else "all")
            prefix = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{label}-"
            directory = Path(tempfile.mkdtemp(dir=self.root, prefix=prefix))
            with (directory/"runner.log").open("w") as log, (directory/RUNNER_LOCK).open("xb") as lifetime:
                fcntl.flock(lifetime, fcntl.LOCK_EX)
                self.running = subprocess.Popen([*RUNNER, *selected], stdout=log, stderr=subprocess.STDOUT,
                                                start_new_session=True, pass_fds=(admission, lifetime.fileno()),
                                                env=dict(self.environment, **self.runtime_inputs, RUN_DIR=str(directory),
                                                         COMPANION_AUTO_PREPARE="1" if agent_repair else "0"))
            return directory.name


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # Polling the timeline is continuous.

    def send_data(self, content, media_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, value, status=200):
        self.send_data(json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def do_GET(self):
        parts = [unquote(part) for part in urlsplit(self.path).path.strip("/").split("/")]
        archive = self.server.archive
        try:
            if len(parts) == 1 and (parts[0] or "index.html") in STATIC:
                name = parts[0] or "index.html"
                self.send_data((ASSETS / name).read_bytes(), STATIC[name] + "; charset=utf-8")
            elif parts == ["api", "runs"]:
                self.send_json(archive.listing())
            elif parts == ["api", "chat"]:
                self.send_json(archive.chat.state() if archive.chat else {"configured": False})
            elif parts[:2] == ["api", "runs"] and len(parts) == 3:
                self.send_json(archive.read(parts[2]))
            elif parts[0] == "evidence" and len(parts) == 3:
                run_dir = direct_child(archive.root, parts[1])
                path = direct_child(run_dir, parts[2])
                if path.name == "reviewed-report.md":
                    snapshot = archive.read(parts[1])
                    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
                    if snapshot["events"]:
                        text = run_summary.render_markdown(snapshot["summary"], exported_at=stamp)
                    else:
                        # Report-only archives predate the event stream. Preserve their actual evidence.
                        original = direct_child(run_dir, "report.md").read_text(encoding="utf-8")
                        text = f"Reviewed report · Run `{parts[1]}` · Exported {stamp}\n\n{run_summary.NO_SNAPSHOT}\n\n{original}"
                        for case, value in sorted(snapshot["reviewed"].items()):
                            text += f"\n- {case} · Human review: {run_summary.REVIEW_LABELS.get(value, value)}"
                    self.send_data(text.encode("utf-8"), "text/plain; charset=utf-8")
                    return
                if path.suffix == ".png":
                    media_type = "image/png"
                elif path.suffix in TEXT_EVIDENCE:
                    media_type = "text/plain; charset=utf-8"
                else:
                    raise FileNotFoundError(path.name)
                self.send_data(path.read_bytes(), media_type)
            else:
                self.send_error(404)
        except (FileNotFoundError, NotADirectoryError):
            self.send_error(404)
        except (ValueError, IsADirectoryError):
            self.send_error(400)

    def do_POST(self):
        chat_paths = {"/api/chat", "/api/chat/stop", "/api/outbox", "/api/chat/mode",
                      "/api/chat/proposals/apply", "/api/chat/proposals/reject"}
        if self.path not in {"/api/start", "/api/rerun", "/api/stop", "/api/skip-repair", "/api/review"} | chat_paths:
            return self.send_error(404)
        origin = f"http://127.0.0.1:{self.server.server_port}"
        if self.headers.get("Origin") != origin or self.headers.get("Host") != origin[7:]:
            return self.send_error(403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= (64 * 1024 if self.path == "/api/chat" else 1024):
                raise ValueError("Invalid request.")
            data = json.loads(self.rfile.read(size))
            if self.path in chat_paths:
                archive = self.server.archive
                chat = archive.chat
                if not chat:
                    raise ValueError("The side chat is not configured for this companion.")
                if self.path == "/api/chat" and isinstance(data, dict) and set(data) == {"text"}:
                    with archive.launch_lock:
                        turn = chat.ask(data["text"])
                    self.send_json({"message": turn}, HTTPStatus.CREATED)
                elif self.path == "/api/chat/mode" and isinstance(data, dict) and set(data) == {"mode", "confirmed"}:
                    busy = "Wait for the active run or page action to finish before switching chat modes."
                    with archive.launch_lock, archive.run_admission(busy):
                        if archive.chat_run_active():
                            raise RuntimeError(busy)
                        mode = chat.set_mode(data["mode"], data["confirmed"])
                    self.send_json({"mode": mode})
                elif self.path == "/api/chat/proposals/apply" and isinstance(data, dict) \
                        and set(data) == {"turn", "change", "catalogConfirmed"} and type(data["catalogConfirmed"]) is bool:
                    busy = "Wait for the active run or page action to finish before applying a proposal."
                    with archive.launch_lock, archive.run_admission(busy):
                        if archive.chat_run_active():
                            raise RuntimeError(busy)
                        status = chat.proposal_action(data["turn"], data["change"], True, data["catalogConfirmed"])
                    self.send_json({"status": status})
                elif self.path == "/api/chat/proposals/reject" and isinstance(data, dict) and set(data) == {"turn", "change"}:
                    self.send_json({"status": chat.proposal_action(data["turn"], data["change"], False)})
                elif self.path == "/api/chat/stop" and data == {}:
                    chat.stop()
                    self.send_json({})
                elif self.path == "/api/outbox" and isinstance(data, dict) and set(data) == {"message"}:
                    self.send_json({"item": chat.send(data["message"])}, HTTPStatus.CREATED)
                else:
                    raise ValueError("Invalid side chat request.")
                return
            if self.path == "/api/stop":
                if not isinstance(data, dict) or set(data) != {"run"} or not isinstance(data["run"], str):
                    raise ValueError("Invalid stop request.")
                self.send_json(self.server.archive.stop_run(data["run"]))
                return
            if self.path == "/api/skip-repair":
                if not isinstance(data, dict) or set(data) != {"run", "repair"} \
                        or not all(isinstance(value, str) for value in data.values()):
                    raise ValueError("Invalid skip request.")
                self.send_json(self.server.archive.skip_repair(data["run"], data["repair"]))
                return
            if self.path == "/api/review":
                if not isinstance(data, dict) or set(data) != {"run", "case", "outcome"}:
                    raise ValueError("Invalid review request.")
                self.server.archive.set_review(data["run"], data["case"], data["outcome"])
                self.send_json({"outcome": data["outcome"]})
                return
            after_run = data.pop("afterRun", None) if isinstance(data, dict) else None
            if after_run is not None and not isinstance(after_run, str):
                raise ValueError("Invalid previous attempt.")
            agent_repair = data.pop("agentRepair", False) if isinstance(data, dict) else False
            if type(agent_repair) is not bool:
                raise ValueError("Agent repair must be explicitly enabled or disabled.")
            if self.path == "/api/start" and data == {"scope": "all"}:
                name = self.server.archive.start(after_run=after_run, agent_repair=agent_repair)
            elif isinstance(data, dict) and set(data) == {"case"} and isinstance(data["case"], str):
                name = self.server.archive.start(data["case"], after_run, agent_repair=agent_repair)
            else:
                raise ValueError("Select one case or all automated cases.")
            self.send_json({"run": name}, HTTPStatus.CREATED)
        except ValueError as error:
            self.send_json({"error": str(error)}, 400)
        except FileNotFoundError:
            self.send_error(404)
        except RuntimeError as error:
            self.send_json({"error": str(error)}, 409)
        except OSError as error:
            self.send_json({"error": str(error)}, 500)


def serve(workspace, port=0, open_browser=False, ready=None, *, runtime_inputs=None):
    workspace.runs.mkdir(parents=True, exist_ok=True)
    archive = Archive(workspace, runtime_inputs=runtime_inputs)
    from side_chat import SideChat
    archive.chat = SideChat(workspace.directory)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.archive = archive
    address = f"http://127.0.0.1:{server.server_port}"
    print(address, flush=True)
    if ready:
        ready(address)
    if open_browser:
        webbrowser.open(address)
    server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path, help="Workspace directory (holds companion.json)")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    serve(Workspace(args.workspace), args.port, args.open, runtime_inputs=paths.take_runtime_inputs())
