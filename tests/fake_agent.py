"""A stand-in for an agent CLI in side chat tests. The latest user message is a JSON script:

  {"answer": "text", "write": ["path", ...], "outbox": {"kind": ..., "title": ..., "body": ...},
   "lock": true, "sleep": 5, "exit": 0}

Summary requests ("Read <file> and follow ...") are answered with a fixed summary.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
prompt = sys.argv[-1]
if prompt.startswith("Read "):
    print("Summary of the earlier turns.")
    sys.exit(0)
context = Path(re.search(r"First read (\S+?):", prompt).group(1)).read_text(encoding="utf-8")
script = json.loads(context.split("## Latest user message\n", 1)[1])
for path in script.get("write", []):
    with open(path, "a", encoding="utf-8") as stream:
        stream.write("changed by the side chat\n")
if "outbox" in script:
    item = script["outbox"]
    subprocess.run([str(ROOT/"bin"/"companion"), "outbox", "add", "--kind", item["kind"], "--title", item["title"],
                    "--body", item["body"]], check=True, stdout=subprocess.DEVNULL)
if script.get("lock"):
    sys.path.insert(0, str(ROOT/"engine"))
    import simulator_lock
    subprocess.run(["shlock", "-p", os.environ["CHAT_TURN_PID"], "-f", str(simulator_lock.path())], check=True)
time.sleep(script.get("sleep", 0))
if "check_environment" in script:
    print("present" if script["check_environment"] in os.environ else "absent")
else:
    print(script.get("answer", "ok"))
sys.exit(script.get("exit", 0))
