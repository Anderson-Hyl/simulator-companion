"""Append one complete runner event. Steps, evidence and verdicts share a case and step ID."""
import json
import sys
from datetime import datetime
from pathlib import Path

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

def append_event(directory, kind, case="", step="", **fields):
    event = dict(fields, kind=kind, case=case, step=step,
                 time=datetime.now().astimezone().isoformat(timespec="milliseconds"))
    with (Path(directory) / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    directory, kind, case, step, *values = sys.argv[1:]
    fields = FIELDS[kind]
    if len(values) != len(fields):
        sys.exit(f"{kind} requires {fields}")
    append_event(directory, kind, case, step, **dict(zip(fields, values)))
