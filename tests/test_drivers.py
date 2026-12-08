"""The driver scripts must never boot a simulator and must handle macOS/iPad targets cleanly."""
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import support
import flow_runner
import paths

ENGINE = support.ROOT/"engine"
FAKE_XCRUN = """#!/bin/bash
if [ "$1 $2 $3" = "simctl list devices" ]; then
    echo "-- iOS 18.4 --"
    echo "    iPhone 13 mini (PHONE-1) ($(cat "$FAKE_STATE_FILE")) "
    echo "    iPad Pro 11-inch (IPAD-1) ($(cat "$FAKE_STATE_FILE")) "
    echo "    Apple Watch (WATCH-1) ($(cat "$FAKE_STATE_FILE")) "
    exit 0
fi
exit 1
"""
FAILING_XCRUN = """#!/bin/bash
echo "simctl must not be called for macOS targets" >&2
exit 99
"""
FAKE_XCODEBUILD = """#!/bin/bash
echo started >> "$FAKE_XCODEBUILD_LOG"
exec sleep 30
"""
FAILING_XCODEBUILD = """#!/bin/bash
echo "ld: framework not found Foo"
exit 65
"""


class DriverBootTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(dir=support.SANDBOX))
        self.bin_dir = self.directory/"bin"
        self.bin_dir.mkdir()
        for name, text in (("xcrun", FAKE_XCRUN), ("xcodebuild", FAKE_XCODEBUILD)):
            (self.bin_dir/name).write_text(text)
            (self.bin_dir/name).chmod(0o755)
        self.state = self.directory/"state"
        self.launches = self.directory/"xcodebuild.log"
        self.work = self.directory/"work"
        (self.work/"driver"/"E2EDriver.xcodeproj").mkdir(parents=True)
        self.environment = dict(os.environ, PATH=f"{self.bin_dir}:{os.environ['PATH']}", FAKE_STATE_FILE=str(self.state),
                                FAKE_XCODEBUILD_LOG=str(self.launches), E2E_WORK=str(self.work), DRIVER_ROOT=str(self.work/"control"),
                                E2E_SIDES="phone", PHONE_UDID="PHONE-1")

    def test_attaching_refuses_a_shut_down_simulator(self):
        self.state.write_text("Shutdown")
        result = subprocess.run([str(ENGINE/"restart-drivers.sh")], env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("not booted", result.stderr)
        self.assertFalse(self.launches.exists(), "xcodebuild must not start, because it would boot the simulator")

    def test_ipad_target_refuses_shutdown_simulator_and_uses_phone_driver(self):
        self.state.write_text("Shutdown")
        env = dict(self.environment, E2E_SIDES="ipad", IPAD_UDID="IPAD-1", IPAD_PLATFORM="ipados")
        env.pop("PHONE_UDID", None)
        result = subprocess.run([str(ENGINE/"restart-drivers.sh")], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("ipad simulator IPAD-1 is not booted", result.stderr)
        self.assertFalse(self.launches.exists())

    def test_same_simulator_session_is_recognized_after_the_side_name_changes(self):
        self.state.write_text("Booted")
        control = self.work/"control"
        control.mkdir()
        (control/"phone.pid").write_text("123456\n")
        ps = self.bin_dir/"ps"
        project = self.work/"driver"/"E2EDriver.xcodeproj"
        ps.write_text(f'#!/bin/bash\necho "123456 /usr/bin/xcodebuild -project {project} '
                      '-scheme PhoneDriver -destination platform=iOS Simulator,id=PHONE-1 test-without-building"\n')
        ps.chmod(0o755)
        env = dict(self.environment, E2E_SIDES="ios", IOS_PLATFORM="ios", IOS_UDID="PHONE-1")
        result = subprocess.run([str(ENGINE/"restart-drivers.sh"), "--check"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        (control/"phone.pid").unlink()
        result = subprocess.run([str(ENGINE/"restart-drivers.sh"), "--check"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("another PhoneDriver session", result.stderr)

    def test_equivalent_destination_spellings_still_block_another_session(self):
        self.state.write_text("Booted")
        ps = self.bin_dir/"ps"
        for destination in ("id=PHONE-1", "id=PHONE-1,platform=iOS Simulator", "platform=iOS Simulator,id=PHONE-10"):
            with self.subTest(destination=destination):
                ps.write_text('#!/bin/bash\necho "123456 /usr/bin/xcodebuild -project /other/E2EDriver.xcodeproj '
                              f'-scheme PhoneDriver -destination {destination} test-without-building"\n')
                ps.chmod(0o755)
                result = subprocess.run([str(ENGINE/"restart-drivers.sh"), "--check"], env=self.environment,
                                        capture_output=True, text=True, timeout=10)
                if destination.endswith("PHONE-10"):
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("another PhoneDriver session", result.stderr)

    def test_stop_cancels_new_session_before_it_becomes_ready(self):
        self.state.write_text("Booted")
        xcodebuild = self.bin_dir/"xcodebuild"
        xcodebuild.write_text('#!/bin/bash\ntrap "" TERM\nprintf "%s\\n" "$$" > "$FAKE_XCODEBUILD_LOG"\nexec sleep 30\n')

        def stopped(line):
            if "Waiting for phone driver" in line:
                support.wait_for(lambda: self.launches.is_file() and self.launches.stat().st_size > 0, 5)
                (self.directory/flow_runner.workspaces.STOP_REQUEST).touch()

        def alive():
            if not self.launches.is_file() or not self.launches.read_text().strip():
                return False
            result = subprocess.run(["ps", "-p", self.launches.read_text().strip(), "-o", "state="], capture_output=True, text=True)
            return bool(result.stdout.strip() and not result.stdout.strip().startswith("Z"))

        try:
            with flow_runner._install_stop_handlers(self.directory), self.assertRaises(flow_runner.RunStopped):
                flow_runner.run_child([str(ENGINE/"restart-drivers.sh")], env=self.environment, on_line=stopped, timeout=12)
            self.assertTrue((self.directory/flow_runner.workspaces.STOP_REQUEST).exists())
            support.wait_for(lambda: not alive(), 2)
        finally:
            if alive():
                os.kill(int(self.launches.read_text()), signal.SIGKILL)

    def test_successful_attachment_leaves_driver_running_after_command_exits(self):
        self.state.write_text("Booted")
        (self.bin_dir/"xcodebuild").write_text(
            "#!/usr/bin/env python3\n"
            "import os, time\n"
            "from pathlib import Path\n"
            "root = Path(os.environ['TEST_RUNNER_DRIVER_DIR'])\n"
            "(root/'status.txt').write_text(f'ready {os.getpid()}\\n')\n"
            "while True:\n"
            "    for request in root.glob('cmd-*.json'):\n"
            "        response = root/request.name.replace('cmd-', 'res-', 1)\n"
            "        response.write_text('{\"ok\":true}')\n"
            "        request.unlink(missing_ok=True)\n"
            "    time.sleep(0.05)\n"
        )
        pid_file = self.work/"control"/"phone.pid"
        try:
            result = flow_runner.run_child([str(ENGINE/"restart-drivers.sh")], env=dict(self.environment, PHONE_BUNDLE="com.example.app"),
                                           on_line=lambda _: None, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout)
            os.kill(int(pid_file.read_text()), 0)
        finally:
            if pid_file.is_file():
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def test_pair_keeps_canonical_cache_when_renamed_and_recognizes_legacy_sessions(self):
        self.state.write_text("Booted")
        cache = self.directory/"cache"
        root = cache/"drivers"
        expected = root/"PHONE-1-WATCH-1"
        legacy = root/"WATCH-1-PHONE-1"
        control = legacy/"control"
        control.mkdir(parents=True)
        (control/"old-iphone.pid").write_text("123456\n")
        (control/"old-watch.pid").write_text("123457\n")
        project = legacy/"driver"/"E2EDriver.xcodeproj"
        ps = self.bin_dir/"ps"
        ps.write_text(f'#!/bin/bash\necho "123456 /usr/bin/xcodebuild -project {project} '
                      '-scheme PhoneDriver -destination platform=iOS Simulator,id=PHONE-1 test-without-building"\n'
                      f'echo "123457 /usr/bin/xcodebuild -project {project} '
                      '-scheme WatchDriver -destination platform=watchOS Simulator,id=WATCH-1 test-without-building"\n')
        ps.chmod(0o755)
        workspace, _, _ = support.workspace()

        def exports(iphone_side, watch_side):
            workspace.config["simulators"] = {iphone_side: "PHONE-1", watch_side: "WATCH-1"}
            plan = dict(support.CATALOG, targets={
                iphone_side: {"platform": "ios", "bundleId": "com.example.ios"},
                watch_side: {"platform": "watchos", "bundleId": "com.example.watch"},
            })
            with mock.patch.object(paths, "CACHE", cache), mock.patch.object(flow_runner, "simctl", return_value=json.dumps({
                "devices": {"runtime.iOS-18": [{"udid": "PHONE-1"}], "runtime.watchOS-11": [{"udid": "WATCH-1"}]},
            })):
                return flow_runner.driver_env(plan, self.directory, workspace)[1]

        before = exports("z-iphone", "a-watch")
        after = exports("a-iphone", "z-watch")
        self.assertEqual(before["E2E_WORK"], str(expected))
        self.assertEqual(after["E2E_WORK"], str(expected))
        self.assertEqual(after["E2E_LEGACY_WORKS"], str(legacy))
        env = dict(self.environment, **after)
        check = [str(ENGINE/"restart-drivers.sh"), "--check"]
        result = subprocess.run(check, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        (control/"old-watch.pid").unlink()
        result = subprocess.run(check, env=env, capture_output=True, text=True, timeout=10)
        self.assertIn("another WatchDriver session", result.stderr)
        self.assertEqual(result.returncode, 2)

    def test_driver_reads_input_from_stdin_without_tracing_the_payload(self):
        control = self.work/"control"/"phone"
        control.mkdir(parents=True)
        (control/"status.txt").write_text("ready\n")
        received = []

        def fake_driver():
            request = support.wait_for(lambda: next(iter(control.glob("cmd-*.json")), None), 6)
            received.append(json.loads(request.read_text()))
            response = control/request.name.replace("cmd-", "res-", 1)
            response.write_text('{"ok":true}')

        driver = threading.Thread(target=fake_driver, daemon=True)
        driver.start()
        command = {"action": "type", "text": "disposable café\ninput"}
        result = subprocess.run([str(ENGINE/"drive.sh"), "phone", "-", "5"], input=json.dumps(command),
                                env=dict(self.environment, RUN_DIR=str(self.directory), COMPANION_TRACE_DRIVE="1"),
                                capture_output=True, text=True, timeout=8)
        driver.join(timeout=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(received, [command])
        self.assertFalse(list(control.glob("cmd-*.json")))
        events = (self.directory/"events.jsonl").read_text()
        self.assertIn("type [redacted]", events)
        self.assertNotIn("disposable", events)

    def test_macos_target_skips_simctl_and_launches_mac_driver(self):
        (self.bin_dir/"xcrun").write_text(FAILING_XCRUN)
        (self.bin_dir/"xcrun").chmod(0o755)
        manifest = json.dumps({
            "mac": {
                "platform": "macos",
                "bundle": "com.example.mac",
                "scheme": "MacDriver",
                "destination": "platform=macOS",
                "udid": "",
                "usesSimulator": False,
            }
        })
        env = dict(self.environment, E2E_SIDES="mac", MAC_PLATFORM="macos", MAC_BUNDLE="com.example.mac",
                   COMPANION_TARGETS_JSON=manifest)
        env.pop("PHONE_UDID", None)
        check = subprocess.run([str(ENGINE/"restart-drivers.sh"), "--check"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(check.returncode, 0, check.stderr)

        pid_file, error_file = self.directory/"mac.pid", self.directory/"mac-error.txt"
        session = subprocess.run([str(ENGINE/"driver-session.sh"), "host", str(pid_file), str(error_file), "/bin/echo", "ok"],
                                 env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(session.returncode, 0, session.stderr)
        self.assertEqual(session.stdout.strip(), "ok")
        self.assertFalse(error_file.exists())

    def test_missing_environment_fixture_stops_before_xcodebuild(self):
        self.state.write_text("Booted")
        hook = self.directory/"prepare-environment.sh"
        hook.write_text("#!/bin/bash\necho 'test fixture is unavailable' >&2\nexit 7\n")
        hook.chmod(0o755)
        result = subprocess.run([str(ENGINE/"ready-drivers.sh")], env=dict(self.environment, COMPANION_PACK=str(self.directory)),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("test fixture is unavailable", result.stderr)
        self.assertFalse(self.launches.exists())

    def test_setup_driver_surfaces_build_errors_without_swallowing_output(self):
        (self.bin_dir/"xcodebuild").write_text(FAILING_XCODEBUILD)
        (self.bin_dir/"xcodebuild").chmod(0o755)
        env = dict(self.environment, E2E_SIDES="mac", MAC_PLATFORM="macos")
        result = subprocess.run([str(ENGINE/"setup-driver.sh")], env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ld: framework not found Foo", result.stderr)

    def test_a_session_ends_when_its_simulator_shuts_down(self):
        self.state.write_text("Booted")
        pid_file, error_file = self.directory/"phone.pid", self.directory/"connection-error.txt"
        session = subprocess.Popen([str(ENGINE/"driver-session.sh"), "PHONE-1", str(pid_file), str(error_file), "xcodebuild"],
                                   env=self.environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            support.wait_for(lambda: self.launches.exists() and pid_file.is_file(), 10)
            time.sleep(1.5)
            self.assertIsNone(session.poll(), "a booted simulator keeps its session")
            self.state.write_text("Shutdown")
            session.wait(timeout=10)
            self.assertIn("is Shutdown, so its driver stopped", error_file.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)
        finally:
            if session.poll() is None:
                session.kill()


if __name__ == "__main__":
    unittest.main()
