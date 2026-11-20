"""Serve one workspace's page: its cases, runs and evidence, the side chat, and the Run buttons."""
import argparse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Lock
from urllib.parse import unquote, urlsplit
import webbrowser

ASSETS = Path(__file__).resolve().parent
sys.path[:0] = [str(ASSETS.parent), str(ASSETS.parent/"chat")]
import paths  # noqa: E402
import simulator_lock  # noqa: E402
from workspace import Workspace, run_started  # noqa: E402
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


def load_events(directory):
    events = []
    display = direct_child(directory, "events.en.jsonl")
    with (display if display.is_file() else direct_child(directory, "events.jsonl")).open(encoding="utf-8") as stream:
        for line in stream:
            if line.endswith("\n"):
                events.append(json.loads(line))
    return events


def legacy_events(directory):
    # Historical Kiro reports contain case verdicts and images, without a step timeline.
    events = []
    report = direct_child(directory, "report.md")
    if not report.exists():
        return events
    for line in report.read_text().splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|", 2)]
        if len(cells) != 3 or not CASE_ID.fullmatch(cells[0]) or cells[1] not in {
            "PASS", "FAIL", "BLOCKED", "UNVERIFIED"
        }:
            continue
        case, status, detail = cells
        events.append(dict(kind="plan", case=case, title=""))
        for item in sorted(directory.glob(f"{case}-*.png")):
            side = "watch" if "watch" in item.name else "phone"
            events.append(dict(kind="image", case=case, step="", side=side, file=item.name))
        events.append(dict(kind="result", case=case, status=status, detail=detail))
    return events


class Archive:
    def __init__(self, workspace):
        self.workspace = workspace
        self.root = workspace.runs
        self.environment = dict(os.environ, COMPANION_WORKSPACE=str(workspace.directory))
        self.catalog = {}
        self.catalog_stamp = None
        self.catalog_error = ""
        self.launch_lock = Lock()
        self.running = None
        self.running_name = None
        self.case_index = {}
        self.chat = None
        self.spec = {"title": workspace.title, "ticket": "", "cases": {}}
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
        self.spec, self.catalog, self.catalog_error = spec, catalog, ""

    def is_busy(self):
        if self.running and self.running.poll() is None:
            return True
        return simulator_lock.owner() is not None

    def chat_holds_simulators(self):
        owner = simulator_lock.owner()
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
        elif case not in self.spec["cases"] or case in self.catalog:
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

    def listing(self):
        self.load_catalog()
        names = self.runs()
        latest = {}
        history = {}
        for name in names:
            directory = direct_child(self.root, name)
            source = next((direct_child(directory, f) for f in ("events.en.jsonl", "events.jsonl", "report.md")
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
                if snapshot["legacy"] or any(e["kind"] == "end" for e in events):
                    self.case_index[name] = (stamp, cases)
            done = self.reviewed_cases(name)
            for case, status in cases.items():
                attempts = history.setdefault(case, [])
                if len(attempts) < 8:
                    attempts.append(dict(run=name, status=status, review=done.get(case)))
            for case in cases.keys() - latest.keys():
                latest[case] = dict(run=name, status=cases[case], review=done.get(case))
        last = self.attempt(names[0]) if names else None
        return dict(runs=names, catalog=self.catalog, suite=self.spec, catalogError=self.catalog_error,
                    busy=self.is_busy() or bool(last and not last["terminal"]), lastAttempt=last,
                    latest=latest, history=history, manualDone=self.reviewed_cases(""), chatHoldsSimulators=self.chat_holds_simulators())

    def attempt(self, name):
        snapshot = self.read(name)
        events = snapshot["events"]
        results = {e["case"]: e["status"] for e in events if e["kind"] == "result"}
        terminal = snapshot["state"] in {"Completed", "Interrupted", "Could not start"} or any(e["kind"] == "end" for e in events)
        return dict(name=name, state=snapshot["state"], terminal=terminal, results=results)

    def read(self, name):
        directory = direct_child(self.root, name)
        if not directory.is_dir():
            raise FileNotFoundError(name)
        modern = direct_child(directory, "events.jsonl").is_file()
        events = load_events(directory) if modern else legacy_events(directory)
        state = "Completed" if not modern else "Preparing"
        if modern:
            for event in events:
                if event["kind"] == "run":
                    if self.running_name == name and self.running:
                        state = "Running" if self.running.poll() is None else "Interrupted"
                    else:
                        try:
                            os.kill(int(event["pid"]), 0)
                            state = "Running"
                        except ProcessLookupError:
                            state = "Interrupted"
                elif event["kind"] == "end":
                    state = event["detail"]
            if state == "Preparing" and not any(e["kind"] == "run" for e in events):
                if self.running_name != name or not self.running or self.running.poll() is not None:
                    state = "Could not start"
            if state == "Interrupted" or any(e["kind"] == "end" for e in events):
                started = {e["case"] for e in events if e["kind"] == "case"}
                finished = {e["case"] for e in events if e["kind"] == "result"}
                for plan in [e for e in events if e["kind"] == "plan" and e["case"] not in finished]:
                    active = plan["case"] in started
                    events.append(dict(kind="result", case=plan["case"], step="", status="BLOCKED" if active else "NOT_RUN",
                                       detail="The runner exited before reporting a verdict." if active else "The case never started."))
        # A launcher may be waiting for the runner to open its event file.
        elif not events and (directory / "runner.log").exists():
            state = "Preparing" if self.running_name == name and self.running and self.running.poll() is None else "Could not start"
        return dict(events=events, state=state, reviewed=self.reviewed_cases(name), legacy=not modern, launcher=(directory / "runner.log").is_file(),
                    report=(directory / "report.md").is_file(),
                    logs=[p.name for p in directory.glob("*-logs.txt") if not p.is_symlink()])

    def start(self, case=None, after_run=None, cases=None):
        """Start one case, the listed cases, or every automated case in a new run folder."""
        self.load_catalog()
        selected = list(cases) if cases else [case] if case is not None else list(self.catalog)
        if not self.catalog or any(key not in self.catalog for key in selected):
            raise ValueError("This case has no automated runner.")
        with self.launch_lock:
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
            with (directory / "runner.log").open("w") as log:
                self.running = subprocess.Popen([*RUNNER, *selected], stdout=log,
                                                stderr=subprocess.STDOUT, start_new_session=True,
                                                env=dict(self.environment, RUN_DIR=str(directory)))
            self.running_name = directory.name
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
                path = direct_child(direct_child(archive.root, parts[1]), parts[2])
                if path.suffix == ".png":
                    media_type = "image/png"
                elif path.suffix in TEXT_EVIDENCE:
                    media_type = "text/plain; charset=utf-8"
                else:
                    raise FileNotFoundError(path.name)
                content = path.read_bytes()
                if path.name == "report.md":
                    reviewed = archive.reviewed_cases(parts[1])
                    if reviewed:
                        labels = {"reviewed": "Reviewed", "passed": "Matches expectation", "failed": "Does not match"}
                        rows = [f"- {case} · Done · {labels[value]}" for case, value in reviewed.items()]
                        content += ("\n## Human review\n\n" + "\n".join(sorted(rows)) + "\n").encode()
                self.send_data(content, media_type)
            else:
                self.send_error(404)
        except (FileNotFoundError, NotADirectoryError):
            self.send_error(404)
        except (ValueError, IsADirectoryError):
            self.send_error(400)

    def do_POST(self):
        chat_paths = {"/api/chat", "/api/chat/stop", "/api/outbox"}
        if self.path not in {"/api/start", "/api/rerun", "/api/review"} | chat_paths:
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
                chat = self.server.archive.chat
                if not chat:
                    raise ValueError("The side chat is not configured for this companion.")
                if self.path == "/api/chat" and isinstance(data, dict) and set(data) == {"text"}:
                    self.send_json({"message": chat.ask(data["text"])}, HTTPStatus.CREATED)
                elif self.path == "/api/chat/stop" and data == {}:
                    chat.stop()
                    self.send_json({})
                elif self.path == "/api/outbox" and isinstance(data, dict) and set(data) == {"message"}:
                    self.send_json({"item": chat.send(data["message"])}, HTTPStatus.CREATED)
                else:
                    raise ValueError("Invalid side chat request.")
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
            if self.path == "/api/start" and data == {"scope": "all"}:
                name = self.server.archive.start(after_run=after_run)
            elif isinstance(data, dict) and set(data) == {"case"} and isinstance(data["case"], str):
                name = self.server.archive.start(data["case"], after_run)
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


def serve(workspace, port=0, open_browser=False, ready=None):
    workspace.runs.mkdir(parents=True, exist_ok=True)
    archive = Archive(workspace)
    if workspace.chat.get("command"):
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
    serve(Workspace(args.workspace), args.port, args.open)
