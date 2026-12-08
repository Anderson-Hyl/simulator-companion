"""Outbox from the side chat to the main agent session that a workspace is bound to.

The outbox lives outside every workspace, keyed by the main session ID, so one hook command serves
every workspace and every project. Records are appended, never rewritten: an item is added once and
each state change is a later record that may carry a note with the main session's reason.

  handoff.py [--session ID] add --kind KIND --title TITLE --body BODY [--evidence PATH ...]
  handoff.py [--session ID] list [--json]
  handoff.py [--session ID] pull
  handoff.py [--session ID] mark ITEM approved|rejected|done [--note NOTE]
  handoff.py deliver        # Prompt/PreInvocation hook: reads hook JSON on stdin (Kiro, Claude, Antigravity)

Without --session, the session comes from COMPANION_MAIN_SESSION or the workspace in COMPANION_WORKSPACE.
"""
import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import paths  # noqa: E402

KINDS = ("repo-change", "finding", "companion-change", "repository-changed", "question", "chat-answer")
STATES = ("pending", "delivered", "approved", "rejected", "done")


def outbox(session):
    if not session or "/" in session or session.startswith("."):
        raise ValueError("A main session ID is required.")
    return paths.OUTBOX/f"{session}.jsonl"


def seen_marker(session):
    return paths.OUTBOX/f"{session}.seen"


def main_session():
    session = os.environ.get("COMPANION_MAIN_SESSION")
    if session:
        return session
    directory = os.environ.get("COMPANION_WORKSPACE")
    if directory:
        config = json.loads((Path(directory)/"companion.json").read_text(encoding="utf-8"))
        if (config.get("main") or {}).get("session"):
            return config["main"]["session"]
    raise ValueError("No main session: pass --session, or bind the workspace with `companion bind`.")


def open_outbox(session):
    """Create the session's outbox, which also tells the hook to record when it sees this session."""
    path = outbox(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def append(session, record):
    with open_outbox(session).open("a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def items(session):
    path = outbox(session)
    found = {}
    if not path.is_file():
        return []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record["event"] == "add":
            found[record["id"]] = {**record, "state": "pending", "history": []}
        elif record["id"] in found:
            found[record["id"]]["state"] = record["state"]
            found[record["id"]]["history"].append({k: record[k] for k in ("state", "time", "note") if k in record})
    return list(found.values())


def add(session, kind, title, body, evidence=(), source="fork", chat_message=None, companion=None):
    if kind not in KINDS or not title.strip() or not body.strip():
        raise ValueError("An item needs a known kind, a title and a body.")
    record = dict(event="add", id=uuid.uuid4().hex[:8], time=now(), kind=kind, title=title.strip(), body=body.strip(),
                  evidence=list(evidence), source=source,
                  companion=str(companion or os.environ.get("COMPANION_WORKSPACE", "")))
    if chat_message:
        record["chatMessage"] = chat_message
    append(session, record)
    return record["id"]


def mark(session, item, state, note=""):
    if state not in STATES or not any(i["id"] == item for i in items(session)):
        raise ValueError("Unknown item or state.")
    append(session, dict(event="state", id=item, state=state, time=now(), **({"note": note.strip()} if note.strip() else {})))


def last_seen(session):
    """When the hook last saw a prompt from this session, or None."""
    try:
        return seen_marker(session).read_text(encoding="utf-8").strip() or None
    except (FileNotFoundError, ValueError):
        return None


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _format_delivery(session, pending):
    command = f"{paths.CLI} outbox --session {session} mark"
    lines = [f"The simulator companion's side chat sent {len(pending)} item(s) for this session. "
             "Show each one to the user and ask whether to approve or reject it before acting on it. "
             "Record every decision with a one-line reason; the side chat reads the reason on its next answer:",
             f"`{command} <id> approved|rejected --note \"<reason>\"`",
             f"After carrying out an approved item: `{command} <id> done --note \"<what changed>\"`.", ""]
    for item in pending:
        lines.append(f"## {item['id']} · {item['kind']} · {item['title']}")
        lines.append(item["body"])
        if item.get("evidence"):
            lines.append("Evidence: " + ", ".join(item["evidence"]))
        if item.get("companion"):
            lines.append("Workspace: " + item["companion"])
        lines.append("")
        mark(session, item["id"], "delivered")
    return "\n".join(lines)


def pull(session):
    """Deliver pending items synchronously via CLI (for agents without a prompt hook)."""
    seen_marker(session).parent.mkdir(parents=True, exist_ok=True)
    seen_marker(session).write_text(now() + "\n", encoding="utf-8")
    pending = [i for i in items(session) if i["state"] == "pending"]
    if not pending:
        return ""
    return _format_delivery(session, pending)


def deliver():
    # Every session's prompts reach this hook. Only a session that owns an outbox gets output, and a
    # failure here must never block the user's prompt, so every error ends quietly.
    # Supports both UserPromptSubmit (`session_id`, plain text stdout) and Antigravity PreInvocation
    # (`conversationId`, JSON stdout with `injectSteps`).
    is_json_protocol = False
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            return 0
        is_json_protocol = "conversationId" in event and "session_id" not in event
        session = event.get("session_id") or event.get("conversationId")
        if not session or not outbox(session).is_file():
            if is_json_protocol:
                print("{}")
            return 0
        seen_marker(session).write_text(now() + "\n", encoding="utf-8")
        pending = [i for i in items(session) if i["state"] == "pending"]
    except (ValueError, KeyError, TypeError, OSError):
        if is_json_protocol:
            print("{}")
        return 0
    if not pending:
        if is_json_protocol:
            print("{}")
        return 0
    text = _format_delivery(session, pending)
    if is_json_protocol:
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]}, ensure_ascii=False))
    else:
        print(text)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--session", help="Main session ID; defaults to the bound workspace's")
    commands = parser.add_subparsers(dest="command", required=True)
    adding = commands.add_parser("add")
    adding.add_argument("--kind", choices=KINDS, required=True)
    adding.add_argument("--title", required=True)
    adding.add_argument("--body", required=True)
    adding.add_argument("--evidence", nargs="*", default=[])
    listing = commands.add_parser("list")
    listing.add_argument("--json", action="store_true")
    commands.add_parser("pull")
    marking = commands.add_parser("mark")
    marking.add_argument("item")
    marking.add_argument("state", choices=STATES[2:])
    marking.add_argument("--note", default="")
    commands.add_parser("deliver")
    args = parser.parse_args(argv)
    if args.command == "deliver":
        return deliver()
    session = args.session or main_session()
    if args.command == "add":
        print(add(session, args.kind, args.title, args.body, args.evidence))
    elif args.command == "mark":
        mark(session, args.item, args.state, args.note)
    elif args.command == "pull":
        text = pull(session)
        if text:
            print(text)
    else:
        found = items(session)
        if args.json:
            print(json.dumps(found, ensure_ascii=False, indent=2))
        for item in [] if args.json else found:
            note = next((h["note"] for h in reversed(item["history"]) if h.get("note")), "")
            print(f"{item['id']}  {item['state']:<9} {item['kind']:<18} {item['title']}" + (f"  · {note}" if note else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as error:
        sys.exit(str(error))
