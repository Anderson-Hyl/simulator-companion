# Feature pack

What only this workspace's feature needs, layered over the app pack named in `companion.json`:

- `step.py`: feature procedures; it replaces the app pack's `step.py` for this workspace, so it merges the app's `PROCEDURES` first.
- `probe.py` (optional): same rule; load the app's probes with `packkit.app_pack_module("probe")` when you extend them.
- `navigation.json` (optional): pages replace the app's pages of the same name; routes are tried before the app's routes.
- `prepare.sh` (optional): runs after the app pack's `prepare.sh`.

Move anything a second feature would need (navigation, sign-in, log probes, covering screens) into the app pack.
