import json
import os
from pathlib import Path
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import urlopen

import support
import flow_runner
import paths
from server import Archive, Handler, ThreadingHTTPServer


class CatalogTests(unittest.TestCase):
    def test_the_example_catalog_is_valid(self):
        flow_runner.validate(json.loads((support.ROOT/"templates"/"catalog.example.json").read_text()))

    def test_procedures_need_a_pack(self):
        catalog = json.loads(json.dumps(support.CATALOG))
        step = catalog["cases"]["A1"]["steps"][0]
        step.pop("commands")
        step["procedure"] = "open-settings"
        workspace, _, _ = support.workspace(catalog)
        with self.assertRaisesRegex(ValueError, "step.py"):
            flow_runner.validate_pack(catalog, workspace)


class DriverEnvironmentTests(unittest.TestCase):
    def test_driver_build_does_not_follow_tmpdir(self):
        workspace, _, _ = support.workspace()
        workspace.config["simulators"] = {"phone": "PHONE-1"}
        devices = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-18-0": [
            {"udid": "PHONE-1", "state": "Booted", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-13-mini"},
            {"udid": "PHONE-2", "state": "Booted", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-15"}]}}
        with mock.patch.object(flow_runner, "simctl", return_value=json.dumps(devices)):
            environments = []
            for temporary in ("/tmp", "/var/folders/elsewhere"):
                with mock.patch.dict(os.environ, {"TMPDIR": temporary}):
                    os.environ.pop("PHONE_UDID", None)
                    environments.append(flow_runner.driver_env(support.CATALOG, support.SANDBOX/"run", workspace)[1])
        self.assertEqual(environments[0]["E2E_WORK"], environments[1]["E2E_WORK"])
        self.assertEqual(environments[0]["E2E_WORK"], str(paths.CACHE/"drivers"/"PHONE-1"))
        self.assertEqual(environments[0]["PHONE_UDID"], "PHONE-1")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.workspace, _, _ = support.workspace()
        self.archive = Archive(self.workspace)

    def test_catalog_edits_show_without_a_restart(self):
        self.assertEqual(self.archive.listing()["suite"]["title"], "Example")
        catalog = dict(support.CATALOG, title="Renamed")
        self.workspace.catalog.write_text(json.dumps(catalog))
        os.utime(self.workspace.catalog, ns=(1, 1))
        self.assertEqual(self.archive.listing()["suite"]["title"], "Renamed")

    def test_an_invalid_catalog_keeps_the_last_good_one(self):
        self.workspace.catalog.write_text(json.dumps(dict(support.CATALOG, cases={})))
        os.utime(self.workspace.catalog, ns=(2, 2))
        listing = self.archive.listing()
        self.assertEqual(list(listing["catalog"]), ["A1"])
        self.assertIn("at least one case", listing["catalogError"])

    def test_evidence_serves_run_files_only(self):
        run = self.workspace.runs/"run1"
        run.mkdir()
        (run/"proof.json").write_text("{}")
        (run/"events.jsonl").write_text("")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.archive = self.archive
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(base + "/evidence/run1/proof.json") as response:
                self.assertTrue(response.headers["Content-Type"].startswith("text/plain"))
            for path in ("/evidence/run1/..%2Fcompanion.json", "/evidence/run1/script.sh", "/evidence/..%2F..%2Fx/a.png"):
                with self.assertRaises(HTTPError) as failure:
                    urlopen(base + path)
                failure.exception.close()
            with urlopen(base + "/markdown.js") as response:
                self.assertIn(b"function markdown", response.read())
        finally:
            server.shutdown()
            server.server_close()


class CommandLineTests(unittest.TestCase):
    def run_cli(self, *args):
        import subprocess
        import sys
        return subprocess.run([sys.executable, str(support.ROOT/"bin"/"companion"), *args], capture_output=True, text=True)

    def test_new_bind_and_outbox(self):
        project = support.repository()
        created = self.run_cli("new", "cli-ws", "--project", str(project), "--phone-bundle", "com.example.app")
        self.assertEqual(created.returncode, 0, created.stderr)
        directory = Path(created.stdout.strip())
        self.assertTrue((directory/"context"/"main-session.md").is_file())
        bound = self.run_cli("bind", "cli-ws", "--session", "sess_cli_bind")
        self.assertEqual(bound.returncode, 0, bound.stderr)
        self.assertEqual(json.loads((directory/"companion.json").read_text())["main"]["session"], "sess_cli_bind")
        added = self.run_cli("outbox", "--session", "sess_cli_bind", "add", "--kind", "finding", "--title", "T", "--body", "B")
        self.assertEqual(added.returncode, 0, added.stderr)
        listed = self.run_cli("outbox", "--session", "sess_cli_bind", "list")
        self.assertIn("finding", listed.stdout)
        doctor = self.run_cli("doctor", "cli-ws")
        self.assertIn("Workspace", doctor.stdout)

    def test_new_pack_starts_from_the_template(self):
        created = self.run_cli("new-pack", "example-pack")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertTrue((Path(created.stdout.strip())/"step.py").is_file())


if __name__ == "__main__":
    unittest.main()
