# Side chat and outbox

## How a turn works

The page's side chat is one conversation per workspace. Each message starts the agent CLI from `companion.json` (`chat.command`, with `{prompt}`) in non-interactive mode, in the workspace folder. The prompt points to a context file the engine writes for that turn:

1. instructions (what it may read, change and run);
2. the main session's brief (`context/main-session.md`);
3. **changed since the brief:** workspace and pack files newer than the brief, and engine commits and uncommitted changes after it; where they disagree with the brief, the files are current;
4. **the outbox** with the main session's decisions and their reasons;
5. the workspace layout, the cases, the recent runs, and the evidence of any `[run · case · step]` reference in the message;
6. the conversation, summarized once it grows past about 60,000 characters.

The answer is Markdown. Evidence file names in backticks become links, and screenshots also show as thumbnails. References open the step on the page.

## What it may do

- Read everything, including the project repositories.
- Edit the workspace (such as `catalog.json`) and the pack. The main session is told which files changed.
- Never write to the project repositories or the engine. Every turn compares them before and after (`git status` plus content hashes); a change is shown under the answer and sent to the main session to keep or revert.
- Drive the simulators only through `engine/chat/simulators.sh`, which takes the simulator lock for the rest of the turn, so Run waits, and attaches the drivers in their own process session, so a killed tool call cannot shut the simulators down. It refuses shut-down simulators (exit 4) unless the person asked to boot them (`--boot`).

## Outbox

Items go to `~/.local/state/simulator-companion/handoff/<main session>.jsonl`, append-only: the side chat adds findings, repository changes and questions (`companion outbox add`), and the person can send any answer with "Send to main session".

A `UserPromptSubmit` hook in the main agent CLI delivers pending items with the person's next message there. An idle session cannot be woken, so items wait for that message. The main session shows each item, asks, and records the decision with a reason:

```sh
companion outbox --session <id> mark <item> approved|rejected --note "<reason>"
companion outbox --session <id> mark <item> done --note "<what changed>"
```

The side chat reads the reasons on its next turn. `companion bind <workspace> --session <id>` points a workspace's outbox at a session; the page shows the target session and when its hook last ran.

## Another agent CLI

- **Side chat:** `companion new ... --agent <name> --chat-command '["<cli>", "<non-interactive flags>", "{prompt}"]'`. The CLI must read files and run shell commands without asking.
- **Hook contract:** run `python3 <engine>/engine/chat/handoff.py deliver` on every user prompt with the hook JSON (`{"session_id": ...}`) on stdin; whatever it prints must reach the agent with the prompt. It prints nothing for sessions without an outbox and exits 0 on any error.
- Verified with kiro-cli 3.5 only. `install.sh` writes the kiro-cli hook (`~/.kiro/hooks/simulator-companion-handoff.json`).
