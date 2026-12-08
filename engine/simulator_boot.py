"""Boot the run's selected simulators before the drivers attach.

A case run should not require a person to boot the pair first. This only starts simulators that
are shut down; a booted device is left alone. Booting starts the device's apps fresh, which is why
the run does it explicitly rather than hiding it in the driver script.
"""
import json
import subprocess
import time


def _run(args, timeout=30):
    return subprocess.run(["xcrun", "simctl", *args], text=True, capture_output=True, timeout=timeout)


def _load(run_fn, collection, timeout=30):
    result = run_fn(["list", "--json", collection], timeout)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or f"xcrun simctl list {collection} failed").strip())
    return json.loads(result.stdout or "{}")


def _devices(run_fn):
    data = _load(run_fn, "devices")
    return {
        device["udid"]: device
        for devices in data.get("devices", {}).values()
        for device in devices
        if device.get("udid")
    }


def _selected_pair_state(run_fn, phones, watches):
    """True when every selected pair is connected, False while waiting, None when there is no pair."""
    try:
        pairs = _load(run_fn, "pairs").get("pairs", {})
    except (RuntimeError, ValueError, subprocess.SubprocessError):
        return False
    states = [(pair.get("state") or "").casefold() for pair in pairs.values()
              if pair.get("phone", {}).get("udid") in phones and pair.get("watch", {}).get("udid") in watches]
    if not states:
        return None
    return all("active" in state and "inactive" not in state and "connected" in state and "disconnected" not in state
               for state in states)


def ensure_booted(target_info, *, emit=lambda text: None, run_fn=_run, timeout=180, pair_timeout=45, sleep_fn=time.sleep):
    """Boot every shutdown simulator in `target_info`, then wait for the selected pair to connect."""
    simulators = {
        side: info for side, info in target_info.items()
        if info.get("usesSimulator") and info.get("udid")
    }
    if not simulators:
        return
    states = _devices(run_fn)
    for side, info in simulators.items():
        udid = info["udid"]
        device = states.get(udid)
        if device is None:
            raise RuntimeError(f"The {side} simulator {udid} is not known to simctl.")
        state = device.get("state", "Unknown")
        name = device.get("name") or udid
        if state == "Booted":
            continue
        if state == "Shutting Down":
            emit(f"The {side} simulator {name} is shutting down; waiting before booting it…")
            deadline = time.monotonic() + min(timeout, 30)
            while state == "Shutting Down" and time.monotonic() < deadline:
                sleep_fn(1)
                state = (_devices(run_fn).get(udid) or {}).get("state", "Unknown")
        if state == "Booted":
            continue
        if state in {"Shutdown", "Shutting Down"}:
            emit(f"Booting the {side} simulator {name}…")
            result = run_fn(["boot", udid], 30)
            if result.returncode:
                detail = (result.stderr or result.stdout or "").strip()
                if "current state: Booted" not in detail:
                    raise RuntimeError(f"Could not boot the {side} simulator {name}: {detail or 'simctl boot failed.'}")
        elif state in {"Booting", "Creating"}:
            emit(f"The {side} simulator {name} is already starting…")
        else:
            raise RuntimeError(f"The {side} simulator {name} is {state}; boot it once manually.")

    deadline = time.monotonic() + timeout
    while True:
        states = _devices(run_fn)
        waiting = [
            f"{side} ({(states.get(info['udid']) or {}).get('state', 'missing')})"
            for side, info in simulators.items()
            if (states.get(info["udid"]) or {}).get("state") != "Booted"
        ]
        if not waiting:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Simulators did not finish booting: " + ", ".join(waiting))
        sleep_fn(1)

    phones = {info["udid"] for info in simulators.values() if info.get("platform") == "ios"}
    watches = {info["udid"] for info in simulators.values() if info.get("platform") == "watchos"}
    if phones and watches:
        deadline = time.monotonic() + pair_timeout
        state = _selected_pair_state(run_fn, phones, watches)
        if state is False:
            emit("Waiting for the paired iPhone and Watch connection…")
        while state is False and time.monotonic() < deadline:
            sleep_fn(1)
            state = _selected_pair_state(run_fn, phones, watches)
        if state is True:
            emit("The paired iPhone and Watch are connected.")
        elif state is False:
            emit("The iPhone/Watch pair is not connected yet; the driver will keep waiting on the target.")
    emit("The selected simulators are ready.")
