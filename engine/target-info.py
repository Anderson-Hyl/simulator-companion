"""Resolve target metadata for shell driver scripts from COMPANION_TARGETS_JSON or env vars."""
import json
import os
import re
import shlex
import sys


def resolve_side(side):
    manifest = json.loads(os.environ.get("COMPANION_TARGETS_JSON") or "{}")
    if side in manifest:
        entry = manifest[side]
        return {
            "platform": entry["platform"],
            "scheme": entry["scheme"],
            "destination": entry["destination"],
            "udid": entry.get("udid") or "",
            "bundle": entry.get("bundle") or "",
            "uses_simulator": bool(entry.get("usesSimulator", entry["platform"] != "macos")),
        }
    prefix = re.sub(r"[^A-Za-z0-9]", "_", side).upper()
    platform = os.environ.get(f"{prefix}_PLATFORM") or (
        "watchos" if side == "watch" else "macos" if side in ("mac", "macos") else "ipados" if side == "ipad" else "ios"
    )
    udid = os.environ.get(f"{prefix}_UDID", "")
    bundle = os.environ.get(f"{prefix}_BUNDLE", "")
    uses_simulator = platform != "macos"
    scheme = "WatchDriver" if platform == "watchos" else "MacDriver" if platform == "macos" else "PhoneDriver"
    if platform == "macos":
        destination = "platform=macOS"
    elif platform == "watchos":
        destination = f"platform=watchOS Simulator,id={udid}"
    else:
        destination = f"platform=iOS Simulator,id={udid}"
    return {
        "platform": platform,
        "scheme": scheme,
        "destination": destination,
        "udid": udid,
        "bundle": bundle,
        "uses_simulator": uses_simulator,
    }


def main():
    args = sys.argv[1:]
    sides = (os.environ.get("E2E_SIDES") or "phone watch").split()
    if args == ["--pair-key"]:
        parts = []
        for side in sides:
            info = resolve_side(side)
            parts.append(f"{side}:{info['platform']}:{info['udid']}:{info['bundle']}")
        print(";".join(parts))
        return
    if args == ["--sim-udids"]:
        for side in sides:
            info = resolve_side(side)
            if info["uses_simulator"] and info["udid"]:
                print(info["udid"])
        return
    if len(args) == 1:
        info = resolve_side(args[0])
        print(f"target_platform={shlex.quote(info['platform'])}")
        print(f"target_scheme={shlex.quote(info['scheme'])}")
        print(f"target_destination={shlex.quote(info['destination'])}")
        print(f"target_udid={shlex.quote(info['udid'])}")
        print(f"target_bundle={shlex.quote(info['bundle'])}")
        print(f"target_uses_simulator={'1' if info['uses_simulator'] else '0'}")
        return
    sys.exit("Usage: target-info.py <side> | --pair-key | --sim-udids")


if __name__ == "__main__":
    main()
