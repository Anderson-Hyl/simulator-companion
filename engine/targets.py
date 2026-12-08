"""Target app declarations and device resolution across iOS, iPadOS, watchOS and macOS.

A catalog's `targets` maps each logical side to either a bundle ID shorthand or an explicit spec:

  {"phone": "com.example.app", "watch": "com.example.app.watchkitapp"}
  {"ipad": "com.example.tablet"}
  {"ios": "com.example.universal"}
  {"mac": "com.example.desktop"}
  {"editor": {"platform": "macos", "bundleId": "com.example.editor"}}
"""
from dataclasses import dataclass
import json
import os
import re
import subprocess

SIDE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
BUNDLE_ID = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+")
PLATFORMS = {"ios", "ipados", "watchos", "macos"}
SHORTHANDS = {
    "phone": ("ios", "iphone"),
    "ipad": ("ipados", "ipad"),
    "ios": ("ios", "any"),
    "watch": ("watchos", "watch"),
    "mac": ("macos", None),
    "macos": ("macos", None),
}


@dataclass(frozen=True)
class TargetSpec:
    side: str
    platform: str
    bundle_id: str
    device_filter: str = None

    @property
    def uses_simulator(self):
        return self.platform != "macos"

    @property
    def driver_scheme(self):
        if self.platform in ("ios", "ipados"):
            return "PhoneDriver"
        if self.platform == "watchos":
            return "WatchDriver"
        return "MacDriver"

    def destination(self, device_id):
        if self.platform in ("ios", "ipados"):
            return f"platform=iOS Simulator,id={device_id}"
        if self.platform == "watchos":
            return f"platform=watchOS Simulator,id={device_id}"
        return "platform=macOS"

    def lock_key(self, device_id=None):
        if not self.uses_simulator:
            return "macos-ui"
        return f"sim-{device_id}" if device_id else f"sim-auto-{self.platform}"

    @property
    def env_prefix(self):
        return re.sub(r"[^A-Za-z0-9]", "_", self.side).upper()


def parse_targets(raw):
    """Validate and normalize `catalog['targets']` into `{side: TargetSpec}`."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError("Declare at least one target app in targets (phone, ipad, ios, watch, mac, or {platform, bundleId}).")
    parsed = {}
    for side, entry in raw.items():
        if not isinstance(side, str) or not SIDE_ID.fullmatch(side):
            raise ValueError(f"Invalid target name {side!r}.")
        if isinstance(entry, str):
            if side not in SHORTHANDS:
                raise ValueError(f"Target {side!r} needs an object {{\"platform\": \"ios|ipados|watchos|macos\", \"bundleId\": \"...\"}} "
                                 f"or a standard side name ({', '.join(SHORTHANDS)}).")
            platform, device_filter = SHORTHANDS[side]
            bundle_id = entry
        elif isinstance(entry, dict) and set(entry) <= {"platform", "bundleId"}:
            platform = entry.get("platform")
            bundle_id = entry.get("bundleId")
            if platform not in PLATFORMS:
                raise ValueError(f"Target {side!r} needs platform in {sorted(PLATFORMS)}.")
            device_filter = {"ios": "any", "ipados": "ipad", "watchos": "watch", "macos": None}[platform]
        else:
            raise ValueError(f"Invalid target definition for {side!r}.")
        if not isinstance(bundle_id, str) or not BUNDLE_ID.fullmatch(bundle_id):
            raise ValueError(f"Invalid app bundle ID for {side!r}: {bundle_id!r}")
        parsed[side] = TargetSpec(side=side, platform=platform, bundle_id=bundle_id, device_filter=device_filter)
    return parsed


def default_simctl(*args):
    return subprocess.check_output(["xcrun", "simctl", *args], text=True)


def _matches_filter(device, spec, explicit_udid):
    if not device.get("isAvailable", True):
        return False
    if explicit_udid:
        return device.get("udid") == explicit_udid
    dtype = device.get("deviceTypeIdentifier", "")
    if spec.device_filter == "iphone":
        return ".iPhone-" in dtype
    if spec.device_filter == "ipad":
        return ".iPad-" in dtype
    return True


def resolve_devices(specs, configured=None, simctl_fn=None):
    """Map each side to its device identifier ('host' for macOS, simulator UDID otherwise)."""
    configured = configured or {}
    simctl_fn = simctl_fn or default_simctl
    chosen = {}
    sim_specs = {side: spec for side, spec in specs.items() if spec.uses_simulator}
    for side, spec in specs.items():
        if not spec.uses_simulator:
            chosen[side] = "host"
    if not sim_specs:
        return chosen

    wanted = {side: os.environ.get(f"{spec.env_prefix}_UDID") or configured.get(side)
              for side, spec in sim_specs.items()}

    if set(sim_specs) == {"phone", "watch"} and sim_specs["phone"].platform == "ios" and sim_specs["watch"].platform == "watchos":
        pairs = json.loads(simctl_fn("list", "--json", "pairs")).get("pairs", {}).values()
        candidates = [{"phone": p["phone"], "watch": p["watch"]} for p in pairs
                      if "phone" in p and "watch" in p]
        candidates = [p for p in candidates if all((wanted[s] or d["udid"]) == d["udid"] for s, d in p.items())]
        booted = [p for p in candidates if all(d.get("state") == "Booted" for d in p.values())]
        choices = booted or candidates
        if len(choices) != 1:
            raise ValueError("Select the paired simulators in companion.json (simulators) or with PHONE_UDID and WATCH_UDID.")
        chosen["phone"] = choices[0]["phone"]["udid"]
        chosen["watch"] = choices[0]["watch"]["udid"]
        return chosen

    available = json.loads(simctl_fn("list", "--json", "devices", "available")).get("devices", {})
    used_udids = set()
    for side, spec in sim_specs.items():
        runtime_token = ".watchOS-" if spec.platform == "watchos" else ".iOS-"
        explicit = wanted[side]
        pool = [d for runtime, items in available.items() if runtime_token in runtime
                for d in items if _matches_filter(d, spec, explicit) and d.get("udid") not in used_udids]
        booted = [d for d in pool if d.get("state") == "Booted"]
        choices = booted or pool
        if len(choices) != 1:
            raise ValueError(f"Select the {side} simulator in companion.json (simulators.{side}) "
                             f"or with {spec.env_prefix}_UDID.")
        udid = choices[0]["udid"]
        chosen[side] = udid
        used_udids.add(udid)
    return chosen
