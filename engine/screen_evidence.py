"""Evaluate declared screen layouts against a single XCTest accessibility snapshot."""
import argparse
import json
from pathlib import Path
import re

NUMBER = r"-?(?:\d+(?:\.\d*)?|\.\d+)"
FRAME = re.compile(r"\{\{(" + NUMBER + r"),\s*(" + NUMBER + r")\},\s*\{(" + NUMBER + r"),\s*(" + NUMBER + r")\}\}")
NODE = re.compile(r"^( *)(?:→\s*)?(\w+)(?: \(Main\))?, 0x[\da-fA-F]+, ")
FIELD = re.compile(r"(?:^|, )(label|identifier): '(.*?)'(?=, (?:identifier|label|value|traits|placeholderValue): |$)")
VALUE = re.compile(r"(?:^|, )value: (.+?)(?=, (?:identifier|label|traits|placeholderValue): |$)")


class ObservationUnavailable(RuntimeError):
    pass


def on_screen(snapshot, layouts):
    """Alternatives contain exact AX markers that must coexist inside one foreground window."""
    subtree = snapshot.partition("Element subtree:")[2].partition("Path to element:")[0]
    windows = []
    window = None
    for line in subtree.splitlines():
        node = NODE.match(line)
        if not node:
            continue
        indent, role = len(node[1]), node[2]
        bounds = FRAME.search(line, node.end())
        if role == "Window":
            window = None
            if bounds:
                left, top, width, height = map(float, bounds.groups())
                if width > 0 and height > 0:
                    window = (left, top, width, height, [])
                    windows.append(window)
        elif window and bounds:
            x, y, w, h = map(float, bounds.groups())
            left, top, width, height, nodes = window
            if w > 0 and h > 0 and left <= x+w/2 < left+width and top <= y+h/2 < top+height:
                fields = line[bounds.end():].strip(", ")
                attrs = dict(FIELD.findall(fields))
                value = VALUE.search(FIELD.sub("",fields))
                if value:
                    attrs["value"] = value[1].removeprefix("'").removesuffix("'")
                attrs["role"] = role
                nodes.append((indent, attrs))
    if not windows:
        raise ObservationUnavailable("The accessibility snapshot has no readable window bounds.")
    # A recognized modal hides the background tree even when its elements retain their frames.
    modal = None
    for *_, nodes in windows:
        for index, (depth, attrs) in enumerate(nodes):
            if attrs["role"] in ("Sheet", "Alert"):
                end = next((i for i in range(index + 1, len(nodes)) if nodes[i][0] <= depth), len(nodes))
                modal = nodes[index:end]
    areas = [modal] if modal is not None else [window[-1] for window in windows]
    for nodes in areas:
        attributes = [attrs.items() for _, attrs in nodes]
        for layout in layouts:
            if all(any(marker.items() <= element for element in attributes) for marker in layout):
                return True
    return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay one device’s screen checks against a saved XCTest tree.")
    parser.add_argument("plan", type=Path)
    parser.add_argument("case")
    parser.add_argument("step")
    parser.add_argument("side", choices=("phone", "watch"))
    parser.add_argument("tree", type=Path)
    args = parser.parse_args()
    try:
        case = json.loads(args.plan.read_text())["cases"][args.case]
        step = next((s for s in case["steps"] if s["id"] == args.step), None)
        checks = [c for c in (step or {}).get("checks", []) if c["on"] == args.side and "layouts" in c]
        if not checks:
            parser.exit(2, "No screen checks declared for that case, step and device.\n")
        snapshot = args.tree.read_text()
        matched = True
        for check in checks:
            result = on_screen(snapshot, check["layouts"])
            print(f"{args.side} · {check['screen']} · {'matched' if result else 'did not match'}")
            matched = matched and result
        parser.exit(0 if matched else 1)
    except (KeyError, TypeError, ValueError, OSError, ObservationUnavailable) as error:
        parser.exit(2, f"Could not verify the screen: {error}\n")
