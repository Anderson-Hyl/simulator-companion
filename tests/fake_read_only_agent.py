"""Read the Ask context and print a canned answer without executing requested actions."""
import json
import os
from pathlib import Path
import re
import sys
import time

assert os.environ["COMPANION_CHAT_MODE"] == "ask"
assert "CHAT_TURN_PID" not in os.environ
prompt = sys.argv[-1]
if prompt.startswith("Read "):
    source = prompt.removeprefix("Read ").split(" and follow the instruction", 1)[0]
    Path(source).read_text(encoding="utf-8")
    print("Ask summary from the read-only adapter.")
else:
    context = Path(re.search(r"First read (.+?): it holds", prompt).group(1)).read_text(encoding="utf-8")
    script = json.loads(context.rsplit("## Latest user message\n", 1)[1])
    print(script.get("activity", ""), file=sys.stderr, flush=True)
    print(script.get("answer", "Read-only answer."), flush=True)
    time.sleep(script.get("sleep", 0))
    sys.exit(script.get("exit", 0))
