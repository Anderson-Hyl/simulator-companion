# Simulator companion

Test a feature or bug end to end on the iOS simulator (alone or paired with a watchOS simulator) with an agent, without touching the project under test. The agent drives the real apps through an XCUITest driver and records evidence for every step; a person reviews it on a local page and asks a side chat about any run. Agents start from `SKILL.md`.

## Install

```sh
git clone https://github.com/Anderson-Hyl/simulator-companion.git ~/Developer/simulator-companion
cd ~/Developer/simulator-companion
./install.sh            # links `companion` into ~/.local/bin and the skill into ~/.kiro/skills,
                        # and installs the kiro-cli hook that delivers the side chat's outbox
./install.sh --also claude,codex   # also link the skill for those CLIs
companion doctor
```

Needs macOS with Xcode and Python 3.9 or newer; nothing else. XcodeGen only after editing `engine/driver/project.yml`. `./uninstall.sh` removes the links and the hook and leaves workspaces and packs.

## Where things live

| what | where |
| --- | --- |
| engine (this repository) | `engine/` runner, driver, page, side chat; `bin/companion`; `templates/`; `references/` |
| packs, one per app | `~/.local/share/simulator-companion/packs/<name>/` |
| workspaces, one per feature or bug | `~/.local/share/simulator-companion/workspaces/<name>/` |
| outbox, hook state, simulator lock | `~/.local/state/simulator-companion/` |
| driver builds | `~/Library/Caches/simulator-companion/drivers/<simulator UDIDs>/` |

`COMPANION_DATA`, `COMPANION_STATE` and `COMPANION_CACHE` move those roots.

## Commands

```
companion workspaces | new | bind | open | stop | cases | run | env | outbox | new-pack | doctor
```

`companion --help` lists their options.

## Tests

```sh
python3 -m unittest discover -s tests     # engine: runner, page server, side chat with a fake agent, outbox, CLI
node --test tests/*.test.mjs              # the page's Markdown renderer
```
