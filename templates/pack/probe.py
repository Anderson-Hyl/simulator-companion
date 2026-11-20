"""Probes for <project>: whether a prerequisite holds, and evidence of a step's outcome. See references/packs.md."""
import sys

from packkit import answer, has, tree


def readiness(name, case, step):
    """("ready" | "missing" | "conflict" | "pending", detail). Name the cause when something is missing."""
    if name == "phone-home":
        snapshot = tree("phone")
        if has(snapshot, "Settings"):
            return "ready", "The phone shows the home screen."
        return "missing", "The phone is not on the home screen."
    raise ValueError(f"Unknown readiness probe {name}.")


def main():
    name, case, step, *outcome = sys.argv[1:]
    if outcome:
        # Outcome probes: `mark <side>` prints {"cursor": ...} before the action; `observe <side>` reads it on stdin
        # and prints {"state": "match" | "mismatch" | "pending", "detail": ...}.
        raise ValueError(f"Unknown outcome probe {name}.")
    state, detail = readiness(name, case, step)
    answer({"state": state, "detail": detail})


if __name__ == "__main__":
    main()
