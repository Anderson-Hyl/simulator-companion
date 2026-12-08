import json
import subprocess
import unittest

import support
import simulator_boot


class FakeSimctl:
    def __init__(self, devices, pairs=None, connected_after=0):
        self.devices = {udid: dict(info) for udid, info in devices.items()}
        self.pairs = pairs or {}
        self.connected_after = connected_after
        self.pair_reads = 0
        self.calls = []

    def __call__(self, args, timeout=30):
        self.calls.append(list(args))
        if args[:3] == ["list", "--json", "devices"]:
            grouped = {"com.apple.CoreSimulator.SimRuntime.iOS-18-0": []}
            for udid, info in self.devices.items():
                grouped["com.apple.CoreSimulator.SimRuntime.iOS-18-0"].append(
                    {"udid": udid, "name": info.get("name", udid), "state": info["state"]}
                )
            return subprocess.CompletedProcess(args, 0, json.dumps({"devices": grouped}), "")
        if args[:3] == ["list", "--json", "pairs"]:
            self.pair_reads += 1
            pairs = {}
            for index, (phone, watch) in enumerate(self.pairs):
                connected = self.pair_reads > self.connected_after
                pairs[str(index)] = {
                    "phone": {"udid": phone}, "watch": {"udid": watch},
                    "state": "(active, connected)" if connected else "(inactive, disconnected)",
                }
            return subprocess.CompletedProcess(args, 0, json.dumps({"pairs": pairs}), "")
        if args[0] == "boot":
            self.devices[args[1]]["state"] = "Booted"
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")


def manifest(phone="PHONE", watch="WATCH"):
    return {
        "phone": {"udid": phone, "usesSimulator": True, "platform": "ios"},
        "watch": {"udid": watch, "usesSimulator": True, "platform": "watchos"},
    }


class SimulatorBootTests(unittest.TestCase):
    def test_boots_shutdown_simulators_and_waits_for_the_pair(self):
        fake = FakeSimctl({"PHONE": {"state": "Shutdown"}, "WATCH": {"state": "Shutdown"}},
                          pairs=[("PHONE", "WATCH")])
        messages = []
        simulator_boot.ensure_booted(manifest(), run_fn=fake, emit=messages.append, sleep_fn=lambda _: None)
        self.assertEqual([call for call in fake.calls if call[0] == "boot"], [["boot", "PHONE"], ["boot", "WATCH"]])
        self.assertIn("The paired iPhone and Watch are connected.", messages)

    def test_leaves_booted_simulators_alone(self):
        fake = FakeSimctl({"PHONE": {"state": "Booted"}, "WATCH": {"state": "Booted"}},
                          pairs=[("PHONE", "WATCH")])
        simulator_boot.ensure_booted(manifest(), run_fn=fake, emit=lambda text: None, sleep_fn=lambda _: None)
        self.assertEqual([call for call in fake.calls if call[0] == "boot"], [])

    def test_waits_for_a_renamed_pair_that_connects_late(self):
        fake = FakeSimctl({"PHONE": {"state": "Shutdown"}, "WATCH": {"state": "Shutdown"}},
                          pairs=[("PHONE", "WATCH")], connected_after=2)
        selected = manifest()
        renamed = {"handset": selected["phone"], "wrist": selected["watch"]}
        simulator_boot.ensure_booted(renamed, run_fn=fake, sleep_fn=lambda _: None, pair_timeout=10)
        self.assertEqual(fake.pair_reads, 3)

    def test_boots_only_the_selected_phone(self):
        fake = FakeSimctl({"PHONE": {"state": "Shutdown"}})
        simulator_boot.ensure_booted(
            {"phone": {"udid": "PHONE", "usesSimulator": True, "platform": "ios"}},
            run_fn=fake, emit=lambda text: None, sleep_fn=lambda _: None,
        )
        self.assertEqual([call for call in fake.calls if call[0] == "boot"], [["boot", "PHONE"]])

    def test_macos_target_does_not_touch_simctl(self):
        fake = FakeSimctl({})
        simulator_boot.ensure_booted(
            {"mac": {"udid": "", "usesSimulator": False, "platform": "macos"}},
            run_fn=fake, emit=lambda text: None, sleep_fn=lambda _: None,
        )
        self.assertEqual(fake.calls, [])

    def test_unknown_simulator_is_reported(self):
        fake = FakeSimctl({})
        with self.assertRaisesRegex(RuntimeError, "not known to simctl"):
            simulator_boot.ensure_booted(manifest(), run_fn=fake, emit=lambda text: None, sleep_fn=lambda _: None)


if __name__ == "__main__":
    unittest.main()
