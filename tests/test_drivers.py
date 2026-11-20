"""The driver scripts must never boot a simulator; xcrun and xcodebuild are fakes on PATH."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import support

ENGINE = support.ROOT/"engine"
FAKE_XCRUN = """#!/bin/bash
# simctl list devices: the phone's state comes from $FAKE_STATE_FILE.
if [ "$1 $2 $3" = "simctl list devices" ]; then
    echo "-- iOS 18.4 --"
    echo "    iPhone 13 mini (PHONE-1) ($(cat "$FAKE_STATE_FILE")) "
    exit 0
fi
exit 1
"""
FAKE_XCODEBUILD = """#!/bin/bash
echo started >> "$FAKE_XCODEBUILD_LOG"
exec sleep 30
"""


class DriverBootTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(dir=support.SANDBOX))
        bin_dir = self.directory/"bin"
        bin_dir.mkdir()
        for name, text in (("xcrun", FAKE_XCRUN), ("xcodebuild", FAKE_XCODEBUILD)):
            (bin_dir/name).write_text(text)
            (bin_dir/name).chmod(0o755)
        self.state = self.directory/"state"
        self.launches = self.directory/"xcodebuild.log"
        work = self.directory/"work"
        (work/"driver"/"E2EDriver.xcodeproj").mkdir(parents=True)
        self.environment = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_STATE_FILE=str(self.state),
                                FAKE_XCODEBUILD_LOG=str(self.launches), E2E_WORK=str(work), DRIVER_ROOT=str(work/"control"),
                                E2E_SIDES="phone", PHONE_UDID="PHONE-1")

    def test_attaching_refuses_a_shut_down_simulator(self):
        self.state.write_text("Shutdown")
        result = subprocess.run([str(ENGINE/"restart-drivers.sh")], env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("not booted", result.stderr)
        self.assertFalse(self.launches.exists(), "xcodebuild must not start, because it would boot the simulator")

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
