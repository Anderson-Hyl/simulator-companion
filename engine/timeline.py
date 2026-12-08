"""Append one complete runner event. Steps, evidence and verdicts share a case and step ID."""
from datetime import datetime
import json
import os
from pathlib import Path
import sys

FIELDS = {
    "run": ("title", "pid"),
    "plan": ("title",),
    "case": (),
    "step": ("action", "expected"),
    "observed": ("detail",),
    "image": ("side", "file"),
    "result": ("status", "detail"),
    "end": ("detail",),
}


def redact_catalog_input(value):
    """Copy a catalog or step definition without literal driver input."""
    if isinstance(value, list):
        return [redact_catalog_input(item) for item in value]
    if isinstance(value, dict):
        return {key: "[redacted]" if key == "text" and value.get("action") == "type" else redact_catalog_input(item)
                for key, item in value.items()}
    return value


def redact_driver_event(event):
    """Hide typed payloads in older timelines when they are read for display or chat."""
    detail = event.get("detail")
    if (event.get("phase") in {"action", "driver"} and isinstance(detail, str) and " · type ‘" in detail):
        return dict(event, detail=detail.split(" · type ‘", 1)[0] + " · type [redacted]")
    return event


def append_event(directory, kind, case="", step="", **fields):
    event = dict(fields, kind=kind, case=case, step=step,
                 time=datetime.now().astimezone().isoformat(timespec="milliseconds"))
    with (Path(directory) / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def _selector_text(cmd):
    parts = []
    if cmd.get("role"):
        parts.append(str(cmd["role"]))
    for key, label in (("identifier", "id"), ("label", "label"), ("title", "title"), ("contains", "contains")):
        if cmd.get(key):
            parts.append(f"{label} ‘{cmd[key]}’")
            break
    if cmd.get("index") is not None:
        parts.append(f"#{cmd['index']}")
    return " ".join(parts)


def format_driver_command(side, cmd):
    """Return a concise, human-readable description of one driver command, or None for internal checks."""
    action = cmd.get("action", "")
    if action == "stop" or (action == "exists" and cmd.get("identifier") == "companion-health-check"):
        return None
    prefix = f"{side.title()} · "
    if action == "activate":
        return f"{prefix}activate {cmd.get('bundleId', '')}".strip()
    if action == "tree":
        return f"{prefix}read accessibility tree"
    if action == "screenshot":
        return f"{prefix}capture screenshot"
    if action == "exists":
        mode = "visible" if cmd.get("onScreen", True) else "present"
        return f"{prefix}check {mode} {_selector_text(cmd) or 'element'}"
    if action == "dismissCover":
        return f"{prefix}verify and dismiss cover via {_selector_text(cmd)}"
    if action in ("tap", "click", "doubleTap", "doubleClick", "rightClick", "longPress", "reveal"):
        if "x" in cmd and "y" in cmd:
            return f"{prefix}{action} ({cmd['x']}, {cmd['y']})"
        return f"{prefix}{action} {_selector_text(cmd) or 'element'}"
    if action == "drag":
        return f"{prefix}drag ({cmd.get('x')}, {cmd.get('y')}) → ({cmd.get('toX')}, {cmd.get('toY')})"
    if action == "swipe":
        return f"{prefix}swipe {cmd.get('direction', '')}".strip()
    if action == "scroll":
        return f"{prefix}scroll dx={cmd.get('deltaX', 0)} dy={cmd.get('deltaY', 0)}"
    if action == "type":
        return f"{prefix}type [redacted]"
    if action == "key":
        mods = "+".join(str(m) for m in (cmd.get("modifiers") or []))
        key_name = str(cmd.get("key", ""))
        combo = f"{mods}+{key_name}" if mods else key_name
        return f"{prefix}key {combo}".strip()
    if action == "crown":
        return f"{prefix}rotate crown {cmd.get('delta', 1)}"
    return f"{prefix}{action}"


def format_check(check):
    """Return a concise, human-readable description of a catalog check before waiting on it."""
    side = check["on"].title()
    within = check.get("within", 10)
    if "probe" in check:
        return f"{side} · probe ‘{check['probe']}’ ({check['mode']}, within {within}s)"
    if "layouts" in check:
        return f"{side} · screen ‘{check['screen']}’ (within {within}s)"
    key = next((k for k in ("identifier", "label", "contains") if k in check), "element")
    val = check.get(key, "")
    state = "visible" if check.get("exists", True) else "absent"
    return f"{side} · {key} ‘{val}’ {state} (within {within}s)"


def _last_event(events_path):
    if not events_path.is_file():
        return None
    try:
        with events_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 4096), os.SEEK_SET)
            tail = stream.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except ValueError:
                continue
    except OSError:
        return None
    return None


def append_unique_observed(directory, case, step, detail, *, phase="driver", file=None):
    """Append an observed event unless the immediate previous event matches identically."""
    last = _last_event(Path(directory) / "events.jsonl")
    if (last and last.get("kind") == "observed" and last.get("case") == case
            and last.get("step") == step and last.get("phase") == phase and last.get("detail") == detail):
        return False
    extra = {"phase": phase}
    if file:
        extra["file"] = file
    append_event(directory, "observed", case, step, detail=detail, **extra)
    return True


if __name__ == "__main__":
    if sys.argv[1:2] == ["--drive"] and len(sys.argv) == 6:
        _, _, directory, case, step, side = sys.argv
        try:
            cmd = json.load(sys.stdin)
        except ValueError:
            sys.exit(0)
        if isinstance(cmd, dict):
            text = format_driver_command(side, cmd)
            if text:
                append_unique_observed(directory, case, step, text, phase="driver")
        sys.exit(0)
    if sys.argv[1:2] == ["--shot"] and len(sys.argv) == 7:
        _, _, directory, case, step, side, out_path = sys.argv
        append_unique_observed(
            directory, case, step,
            f"{side.title()} · capture screenshot {Path(out_path).name}",
            phase="driver",
        )
        sys.exit(0)
    directory, kind, case, step, *values = sys.argv[1:]
    fields = FIELDS[kind]
    if len(values) != len(fields):
        sys.exit(f"{kind} requires {fields}")
    append_event(directory, kind, case, step, **dict(zip(fields, values)))
