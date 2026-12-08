"""Evaluate declared screen layouts against a single XCTest accessibility snapshot."""
import argparse
import hashlib
import json
from pathlib import Path
import re

NUMBER = r"-?(?:\d+(?:\.\d*)?|\.\d+)"
FRAME = re.compile(r"\{\{(" + NUMBER + r"),\s*(" + NUMBER + r")\},\s*\{(" + NUMBER + r"),\s*(" + NUMBER + r")\}\}")
NODE = re.compile(r"^( *)(?:→\s*)?(\w+)(?: \(Main\))?, 0x[\da-fA-F]+, ")
TRAIT = r"(?:Focused|Selected|Disabled)"
FIELD = re.compile(r"(?:^|, )(label|identifier|title): '(.*?)'(?=, (?:(?:identifier|label|title|value|traits|placeholderValue): |" + TRAIT + r"(?:,|$))|$)")
VALUE = re.compile(r"(?:^|, )value: (.+?)(?=, (?:(?:identifier|label|title|traits|placeholderValue): |" + TRAIT + r"(?:,|$))|$)")
OVERLAY_ROLES = {"Alert", "Sheet", "Dialog", "Popover"}
INTERACTIVE_ROLES = {
    "Button", "TextField", "SecureTextField", "Switch", "Link", "Tab",
    "RadioButton", "Cell", "MenuItem", "PopUpButton", "CheckBox",
    "NavigationBar", "TabBar", "TabGroup",
}


class ObservationUnavailable(RuntimeError):
    pass


def _parse_attrs(role, tail):
    fields = tail.strip(", ")
    attrs = dict(FIELD.findall(fields))
    value = VALUE.search(FIELD.sub("", fields))
    if value:
        attrs["value"] = value[1].removeprefix("'").removesuffix("'")
    attrs["role"] = role
    if re.search(r"(?:^|, )Selected(?:,|$)", fields):
        attrs["selected"] = True
        attrs["skipNavigation"] = True
    if re.search(r"(?:^|, )Disabled(?:,|$)", fields):
        attrs["disabled"] = True
        attrs["skipNavigation"] = True
    return attrs


def _parse_windows(snapshot):
    """Parse readable foreground windows and their contained nodes `(indent, attrs, frame)`."""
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
            if w > 0 and h > 0 and left <= x + w / 2 < left + width and top <= y + h / 2 < top + height:
                attrs = _parse_attrs(role, line[bounds.end():])
                nodes.append((indent, attrs, (x, y, w, h)))
    return windows


def foreground_areas(snapshot):
    """Return visible AX nodes grouped by window, or only the covering modal's subtree."""
    windows = _parse_windows(snapshot)
    if not windows:
        raise ObservationUnavailable("The accessibility snapshot has no readable window bounds.")
    # A recognized modal hides the background tree even when its elements retain their frames.
    modal = None
    for *_, nodes in windows:
        stripped = [(indent, attrs) for indent, attrs, _ in nodes]
        for index, (depth, attrs) in enumerate(stripped):
            if attrs["role"] in OVERLAY_ROLES:
                end = next((i for i in range(index + 1, len(stripped)) if stripped[i][0] <= depth), len(stripped))
                modal = stripped[index:end]
    return [modal] if modal is not None else [[(indent, attrs) for indent, attrs, _ in window[-1]] for window in windows]


def _format_element(attrs, frame):
    parts = [attrs["role"]]
    for key in ("label", "title", "identifier", "value"):
        if key in attrs and attrs[key]:
            parts.append(f"{key}={attrs[key]!r}")
    if attrs.get("selected"):
        parts.append("Selected")
    if attrs.get("disabled"):
        parts.append("Disabled")
    x, y, w, h = frame
    parts.append(f"{{{{{round(x)},{round(y)}}},{{{round(w)},{round(h)}}}}}")
    return " ".join(parts)


def summarize_tree(snapshot, max_elements=80):
    """Return a concise digest of visible windows, overlays, and meaningful on-screen elements."""
    windows = _parse_windows(snapshot)
    if not windows:
        return "No readable foreground window bounds in snapshot."
    lines = [
        "Windows: " + ", ".join(
            f"{{{{{round(l)},{round(t)}}},{{{round(w)},{round(h)}}}}}" for l, t, w, h, _ in windows
        )
    ]
    overlays = []
    elements = []
    for *_, nodes in windows:
        for _, attrs, frame in nodes:
            role = attrs["role"]
            is_overlay = role in OVERLAY_ROLES or attrs.get("identifier") == "PopoverDismissRegion"
            if is_overlay:
                overlays.append(_format_element(attrs, frame))
            has_text = any(attrs.get(k) for k in ("label", "title", "identifier", "value"))
            if has_text or role in INTERACTIVE_ROLES:
                elements.append(_format_element(attrs, frame))
    if overlays:
        lines.append("Overlays detected: " + "; ".join(overlays[:10]))
    shown = elements[:max_elements]
    lines.append(f"Visible elements ({len(shown)} of {len(elements)}):")
    lines.extend(f"- {item}" for item in shown)
    if len(elements) > max_elements:
        lines.append(f"- ... ({len(elements) - max_elements} more)")
    return "\n".join(lines)


def visible_text_excerpt(snapshot, max_items=8, max_chars=180):
    """Return a concise single-line digest of distinct visible text in the foreground window."""
    try:
        areas = foreground_areas(snapshot)
    except ObservationUnavailable:
        return ""
    seen = set()
    items = []
    for nodes in areas:
        for _, attrs in nodes:
            text = (attrs.get("label") or attrs.get("title") or attrs.get("value") or "").strip()
            if not text or text in seen:
                continue
            seen.add(text)
            shown = text if len(text) <= 48 else text[:45] + "…"
            items.append(f"‘{shown}’")
            if len(items) >= max_items:
                break
        if len(items) >= max_items:
            break
    if not items:
        return ""
    joined = ", ".join(items)
    if len(joined) > max_chars:
        return joined[:max_chars - 1].rstrip(" ,") + "…"
    return joined


def screen_fingerprint(snapshot):
    """Return a short hash representing the visible AX markers and overlays of `snapshot`."""
    windows = _parse_windows(snapshot)
    if not windows:
        return "no-window"
    tokens = set()
    for *_, nodes in windows:
        for _, attrs, _ in nodes:
            role = attrs["role"]
            is_overlay = role in OVERLAY_ROLES or attrs.get("identifier") == "PopoverDismissRegion"
            markers = (role, attrs.get("label", ""), attrs.get("title", ""), attrs.get("identifier", ""))
            if is_overlay or any(markers[1:]):
                tokens.add(("overlay" if is_overlay else "node",) + markers)
    payload = json.dumps(sorted(tokens), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def navigation_tab(areas, names):
    """Discover a unique platform navigation tab, never a similarly named content button."""
    candidates = []
    for nodes in areas:
        container = None
        depth = -1
        for indent, attrs in nodes:
            if indent <= depth:
                container = None
            role = attrs['role']
            if role in ('TabBar', 'TabGroup'):
                container, depth = role, indent
            elif (container and (container == 'TabBar' or indent == depth + 2)
                  and role in (('Tab', 'Button') if container == 'TabBar' else ('Tab', 'RadioButton'))
                  and not attrs.get('skipNavigation')):
                for key in ('label', 'title'):
                    if attrs.get(key) in names:
                        candidates.append({key: attrs[key], 'role': role, 'tabContainer': container})
                        break
    return candidates[0] if len(candidates) == 1 else None


def on_screen(snapshot, layouts):
    return layout_matches(foreground_areas(snapshot), layouts)


def layout_matches(areas, layouts):
    """Alternatives contain exact AX markers that must coexist inside one foreground window."""
    for nodes in areas:
        attributes = [attrs.items() for _, attrs in nodes]
        for layout in layouts:
            if all(any(marker.items() <= element for element in attributes) for marker in layout):
                return True
    return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay one target's screen checks against a saved XCTest tree.")
    parser.add_argument("plan", type=Path)
    parser.add_argument("case")
    parser.add_argument("step")
    parser.add_argument("side")
    parser.add_argument("tree", type=Path)
    args = parser.parse_args()
    try:
        case = json.loads(args.plan.read_text())["cases"][args.case]
        step = next((s for s in case["steps"] if s["id"] == args.step), None)
        checks = [c for c in (step or {}).get("checks", []) if c["on"] == args.side and "layouts" in c]
        if not checks:
            parser.exit(2, "No screen checks declared for that case, step and target.\n")
        snapshot = args.tree.read_text()
        matched = True
        for check in checks:
            result = on_screen(snapshot, check["layouts"])
            print(f"{args.side} · {check['screen']} · {'matched' if result else 'did not match'}")
            matched = matched and result
        parser.exit(0 if matched else 1)
    except (KeyError, TypeError, ValueError, OSError, ObservationUnavailable) as error:
        parser.exit(2, f"Could not verify the screen: {error}\n")
