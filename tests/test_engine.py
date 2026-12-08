import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import support
import flow_runner
import handoff
import paths
import scenario_builder
import screen_evidence
import timeline
from server import Archive, Handler, ThreadingHTTPServer
from side_chat import SideChat
from test_side_chat import proposal_change, proposal_text


class CatalogTests(unittest.TestCase):
    def test_the_example_catalog_is_valid(self):
        flow_runner.validate(json.loads((support.ROOT/"templates"/"catalog.example.json").read_text()))

    def test_env_accepts_empty_cases_but_list_still_requires_cases(self):
        targets = {"editor": {"platform": "macos", "bundleId": "com.example.editor"}}
        ws, _, _ = support.workspace({"title": "Explore", "targets": targets, "cases": {}})
        command = [str(support.ROOT/"bin"/"companion")]
        env = subprocess.check_output([*command, "env", ws.name], text=True)
        self.assertIn("export COMPANION_PRIMARY_SIDE=editor\n", env)
        self.assertIn("export COMPANION_SIDES=editor\n", env)
        self.assertIn("export EDITOR_BUNDLE=com.example.editor\n", env)
        listing = subprocess.run([*command, "cases", ws.name], capture_output=True, text=True)
        self.assertNotEqual(listing.returncode, 0)
        self.assertIn("at least one case", listing.stderr)

    def test_procedures_need_a_pack(self):
        catalog = json.loads(json.dumps(support.CATALOG))
        step = catalog["cases"]["A1"]["steps"][0]
        step.pop("commands")
        step["procedure"] = "open-settings"
        workspace, _, _ = support.workspace(catalog)
        with self.assertRaisesRegex(ValueError, "step.py"):
            flow_runner.validate_pack(catalog, workspace)


class ScreenshotPolicyTests(unittest.TestCase):
    def test_successful_ui_steps_capture_involved_targets_and_failed_setup_captures_all(self):
        devices = {"phone": "PHONE-1", "watch": "WATCH-1"}
        step = {"checks": [{"on": "watch"}]}
        self.assertEqual(flow_runner.screenshot_sides(step, devices, None), ["watch"])
        self.assertEqual(flow_runner.screenshot_sides(dict(step, capture=["phone"]), devices, None), ["phone"])
        self.assertEqual(flow_runner.screenshot_sides(dict(step, setup=True), devices, None), [])
        self.assertEqual(flow_runner.screenshot_sides(dict(step, setup=True), devices, "not ready"), ["phone", "watch"])


class HeadlessPackTests(unittest.TestCase):
    @staticmethod
    def catalog():
        case = dict(support.CATALOG["cases"]["A1"], method="headless")
        case.pop("steps")
        return {"title": "Sample pack", "cases": {key: dict(case, title=key) for key in ("ok", "wrong", "unavailable")}}

    def test_pack_runs_without_a_target_or_desktop_and_reports_distinct_verdicts(self):
        plan = self.catalog()
        workspace, _, _ = support.workspace(plan)
        workspace.config["pack"] = str(workspace.directory/"pack")
        workspace.pack.mkdir()
        (workspace.pack/"headless.py").write_text(
            "import pathlib, sys\ncase, run = sys.argv[1:]\n"
            "assert pathlib.Path(run) == pathlib.Path.cwd()\n"
            "sys.exit({'ok': 0, 'wrong': 1, 'unavailable': 2}[case])\n")
        workspace.save()
        archive = Archive(workspace)
        self.assertEqual(set(archive.catalog), set(plan["cases"]))
        with mock.patch.object(archive, "_lock_owner", return_value=12345):
            run = archive.start()
            self.assertEqual(archive.running.wait(timeout=10), 1)
        rows = [json.loads(line) for line in (workspace.runs/run/"events.jsonl").read_text().splitlines()]
        self.assertEqual({row["case"]: row["status"] for row in rows if row["kind"] == "result"},
                         {"ok": "PASS", "wrong": "FAIL", "unavailable": "BLOCKED"})

    def test_headless_feature_hook_can_extend_shared_app_pack_without_devices(self):
        plan = self.catalog()
        ws, _, _ = support.workspace(plan)
        feature = ws.directory / "pack"
        feature.mkdir()
        ws.config["pack"] = str(feature)
        self.assertEqual(ws.pack_layers, [feature], "legacy single pack must run its prepare hooks only once")
        app = ws.directory / "shared"
        app.mkdir()
        ws.config["pack"] = str(app)
        (app/"shared.py").write_text("answer = 42\n")
        (app/"headless.py").write_text("raise RuntimeError('feature should override this')\n")
        (feature/"headless.py").write_text(
            "from packkit import app_pack_module\nimport os, pathlib\n"
            "assert app_pack_module('shared').answer == 42\n"
            "assert pathlib.Path(os.environ['RUN_DIR']) == pathlib.Path.cwd()\n")
        self.assertEqual(flow_runner.execute_headless(plan, ["ok"], ws.runs/"layered", ws), 0)

    def test_screenshot_is_evidence_not_a_verdict(self):
        plan = self.catalog()
        workspace, _, _ = support.workspace(plan)
        workspace.config["pack"] = str(workspace.directory/"pack")
        workspace.pack.mkdir()
        (workspace.pack/"headless.py").write_text(
            "import base64, os, pathlib, sys\ncase = sys.argv[1]\n"
            "png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+pZ1kAAAAASUVORK5CYII=')\n"
            "path = pathlib.Path(os.environ['COMPANION_SCREENSHOT_PATH'])\n"
            "if case != 'ok': path.write_bytes(png)\n"
            "sys.exit({'ok': 0, 'wrong': 1, 'unavailable': 3}[case])\n")
        run = workspace.runs/"proof"
        flow_runner.execute_headless(plan, list(plan["cases"]), run, workspace)
        events = [json.loads(line) for line in (run/"events.jsonl").read_text().splitlines()]
        self.assertEqual({e["case"]: e["status"] for e in events if e["kind"] == "result"},
                         {"ok": "PASS", "wrong": "FAIL", "unavailable": "UNVERIFIED"})
        self.assertEqual([e["file"] for e in events if e["kind"] == "image"], ["wrong+headless.png", "unavailable+headless.png"])
        self.assertIn("No rendered-surface screenshot", (run/"report.md").read_text())

    def test_a_mixed_catalog_does_not_run_native_cases_as_a_headless_fallback(self):
        plan = self.catalog()
        plan["targets"] = support.CATALOG["targets"]
        plan["cases"].update(support.CATALOG["cases"])
        self.assertEqual(flow_runner.eligible_cases(plan, False), ["ok", "wrong", "unavailable"])
        self.assertEqual(flow_runner.eligible_cases(plan, True), ["A1"])
        self.assertEqual(flow_runner.eligible_cases(support.CATALOG, False), ["A1"])


class SceneNavigationTests(unittest.TestCase):
    def setUp(self):
        self.step = {"id": "prepare", "checks": [{"on": "mac", "screen": "Library", "layouts": [[{"identifier": "library"}]]}],
                     "readiness": {"routes": [self.route("preview", "close"), self.route("home", "open")]}}

    @staticmethod
    def route(page, control):
        return {"from": page, "layouts": [[{"identifier": page}, {"identifier": control}]],
                "action": "click", "control": {"identifier": control}}

    @staticmethod
    def tree(*controls, sheet=False):
        lines = ["Element subtree:", "  Window, 0x01, {{0, 0}, {400, 300}}"]
        if sheet:
            # The destination remains in the background tree, but is not ready for interaction.
            lines.extend(["    Button, 0x02, {{5, 5}, {60, 20}}, identifier: 'library'",
                          "    Sheet, 0x03, {{10, 10}, {200, 150}}, label: 'Preview'"])
        return "\n".join(lines + [f"      Button, 0x04, {{{{20, 20}}, {{40, 20}}}}, identifier: '{key}'" for key in controls])

    def navigate(self, snapshots, drive):
        with mock.patch.object(flow_runner, "read_screen", side_effect=snapshots), mock.patch.object(flow_runner.time, "sleep"):
            return flow_runner.setup_readiness(self.step, "C1", {}, drive, lambda text: None)

    def test_sheet_then_home_then_goal_without_repeating_a_slow_transition(self):
        sheet = self.tree("preview", "close", sheet=True)
        drive = mock.Mock()
        ready, _ = self.navigate([sheet, sheet, self.tree("home", "open"), self.tree("library")], drive)
        self.assertTrue(ready)
        self.assertEqual([call.args[1]["identifier"] for call in drive.call_args_list], ["close", "open"])

    def test_check_only_setup_discovers_an_exact_destination_tab_without_a_pack(self):
        self.step.pop('readiness')
        self.step['setup'] = True
        flow_runner.apply_pack_navigation({'targets': {'mac': 'com.example.library'}, 'cases': {'case': {'steps': [self.step]}}}, None)
        # A content button with the same label must never be chosen in place of the tab.
        start = self.tree() + "\n    Button, 0x02, {{4, 4}, {60, 20}}, label: 'Library'\n    TabGroup, 0x03, {{0, 0}, {200, 30}}\n      RadioButton, 0x04, {{20, 0}, {60, 20}}, title: 'Library'"
        drive = mock.Mock()
        ready, _ = self.navigate([start, start, self.tree('library')], drive)
        self.assertTrue(ready)
        drive.assert_called_once_with('mac', dict(action='click', requireUniqueHittable=True, title='Library', role='RadioButton', tabContainer='TabGroup'))

    def test_tab_discovery_ignores_covered_and_selected_controls(self):
        bar = self.tree() + "\n    TabBar, 0x02, {{0, 0}, {200, 30}}\n      Button, 0x03, {{20, 0}, {60, 20}}, label: 'Library'"
        for snapshot in (bar + ', Selected', bar + "\n    Alert, 0x04, {{10, 20}, {150, 100}}, label: 'Confirm'"):
            self.assertIsNone(flow_runner.navigation_tab(flow_runner.foreground_areas(snapshot), {'Library'}))

    def test_two_projects_can_supply_different_paths_to_the_same_goal(self):
        for entry, side in [('Workspace', 'mac'), ('Dashboard', 'phone')]:
            with self.subTest(entry=entry):
                goal = {'on': side, 'screen': 'Library', 'layouts': [[{'identifier': 'library'}]]}
                self.step = {'id': 'prepare', 'setup': True, 'checks': [goal]}
                plan = {'targets': {side: 'com.example.reader'}, 'cases': {'read': {'steps': [self.step]}}}
                workspace, _, _ = support.workspace(plan)
                pack = workspace.directory/'pack'; pack.mkdir()
                route = dict(self.route(entry, 'browse'), to='Shelf')
                route['layouts'][0][1]['role'] = 'Button'
                nav = {side: {'routes': [dict(self.route(entry, 'unrelated'), to='Account'), route,
                                          dict(self.route('Shelf', 'open'), to='Library')]}}
                (pack/'navigation.json').write_text(json.dumps(nav))
                flow_runner.apply_pack_navigation(plan, pack)
                drive = mock.Mock()
                start = self.tree(entry, 'unrelated', 'browse') + "\n        StaticText, 0x05, {{20, 20}, {20, 20}}, identifier: 'browse'"
                self.navigate([start, self.tree('Shelf', 'open'), self.tree('library')], drive)
                self.assertEqual([call.args[1]['identifier'] for call in drive.call_args_list], ['browse', 'open'])
                self.assertEqual(drive.call_args_list[0].args[1]['role'], 'Button')

    def test_reaching_page_without_required_data_does_not_click_away_or_pass(self):
        self.step['readiness']['page'] = [[{'identifier': 'page-heading'}]]
        self.step['checks'][0]['within'] = 0
        drive = mock.Mock()
        with self.assertRaisesRegex(flow_runner.ObservationUnavailable, 'Reached the destination page'):
            self.navigate([self.tree('home', 'open', 'page-heading')], drive)
        drive.assert_not_called()

    def test_window_transition_and_temporarily_unhittable_control_do_not_block_setup(self):
        start = self.tree('home', 'open')
        drive = mock.Mock(side_effect=[flow_runner.NavigationNotHittable('not hittable yet'), {'ok': True}])
        ready, detail = self.navigate(['no window yet', start, start, self.tree('library')], drive)
        self.assertTrue(ready)
        self.assertIn('after 1 navigation action', detail)
        self.assertEqual(drive.call_count, 2)

    def test_cycle_stops_before_clicking_the_first_control_again(self):
        drive = mock.Mock()
        start = self.tree("home", "open")
        with self.assertRaisesRegex(flow_runner.ObservationUnavailable, "loop"):
            self.navigate([start, self.tree("preview", "close"), start], drive)
        self.assertEqual(drive.call_count, 2)

    def test_unrecognized_sheet_never_triggers_a_generic_close(self):
        self.step["checks"][0]["within"] = 0
        drive = mock.Mock()
        with self.assertRaisesRegex(flow_runner.ObservationUnavailable, "No known safe route"):
            self.navigate([self.tree("close", sheet=True)], drive)
        drive.assert_not_called()


class CoveringPreflightTests(unittest.TestCase):
    dialog = {"from": "Tips", "layouts": [[{"role": "Sheet", "label": "Preview"},
              {"role": "Button", "identifier": "tip-dismiss"}]], "action": "tap", "control": {"identifier": "tip-dismiss"}}
    custom = {"from": "Map card", "layouts": [[{"identifier": "map-card"}]], "procedure": "dismiss-card"}

    def clear(self, snapshots, rules, drive, dismiss, **kwargs):
        with mock.patch.object(flow_runner, "read_screen", side_effect=snapshots), mock.patch.object(flow_runner, "sleep_interruptible"):
            flow_runner.clear_coverings("phone", rules, drive, dismiss, lambda text: None, **kwargs)

    def test_clear_screen_sends_no_input(self):
        drive, dismiss = mock.Mock(), mock.Mock()
        self.clear([SceneNavigationTests.tree("map")], [self.dialog, self.custom], drive, dismiss)
        drive.assert_not_called()
        dismiss.assert_not_called()

    def test_stacked_known_coverings_are_rechecked_between_actions(self):
        drive, dismiss = mock.Mock(), mock.Mock()
        tip = SceneNavigationTests.tree("tip-dismiss", sheet=True)
        self.clear([tip, tip, SceneNavigationTests.tree("map-card"), SceneNavigationTests.tree("map")],
                   [self.dialog, self.custom], drive, dismiss)
        drive.assert_called_once_with("phone", {"action": "tap", "identifier": "tip-dismiss", "role": "Button", "requireUniqueHittable": True})
        dismiss.assert_called_once_with("dismiss-card", "phone")

    def test_unrecognized_popover_stops_before_using_controls_beneath_it(self):
        drive, dismiss = mock.Mock(), mock.Mock()
        covered = SceneNavigationTests.tree("map-card") + "\n    Popover, 0x05, {{10, 20}, {150, 100}}, label: 'Confirm'"
        with self.assertRaisesRegex(flow_runner.ObservationUnavailable, "unrecognized overlay"):
            self.clear([covered], [self.custom], drive, dismiss)
        drive.assert_not_called()
        dismiss.assert_not_called()

    def test_reappearing_covering_is_not_dismissed_twice(self):
        drive, dismiss = mock.Mock(), mock.Mock()
        card = SceneNavigationTests.tree("map-card")
        with self.assertRaisesRegex(flow_runner.ObservationUnavailable, "no action repeated"):
            self.clear([card, SceneNavigationTests.tree("tip-dismiss", sheet=True), card],
                       [self.dialog, self.custom], drive, dismiss)
        drive.assert_called_once()
        dismiss.assert_called_once()


class DriverEnvironmentTests(unittest.TestCase):
    def test_pack_input_can_outlast_xctest_idle_wait_without_extending_health_checks(self):
        import packkit
        with mock.patch('packkit.subprocess.run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true}', '')) as run:
            packkit.drive('phone', 'tap', label='Settings')
            args, kwargs = run.call_args
            self.assertGreater(int(args[0][-1]), 120)
            self.assertGreater(kwargs['timeout'], int(args[0][-1]))
            packkit.drive('phone', 'exists', identifier='health', deadline=8)
            args, kwargs = run.call_args
            self.assertLessEqual(int(args[0][-1]), 8)
            self.assertEqual(kwargs['timeout'], 8)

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

    def test_listing_neither_creates_nor_follows_the_run_admission_file(self):
        admission = self.workspace.directory/".run-admission.lock"
        self.assertFalse(self.archive.listing()["busy"])
        self.assertFalse(admission.exists())
        target = self.workspace.directory/"unrelated-file"
        target.write_text("stay unchanged")
        admission.symlink_to(target)
        with target.open("r+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(self.archive.listing()["busy"])
        self.assertTrue(admission.is_symlink())
        self.assertEqual(target.read_text(), "stay unchanged")

    def test_listing_exposes_target_platforms_for_viewer_frames(self):
        catalog = json.loads(json.dumps(support.CATALOG))
        catalog["targets"] = {"mac": "com.example.mac", "ipad": "com.example.ipad"}
        catalog["cases"]["A1"]["steps"][0]["commands"] = [{"on": "mac", "action": "click", "label": "Settings"}]
        catalog["cases"]["A1"]["steps"][0]["checks"] = [{"on": "ipad", "exists": True, "label": "Settings"}]
        workspace, _, _ = support.workspace(catalog)
        archive = Archive(workspace)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.archive = archive
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(base + "/api/runs") as response:
                listing = json.loads(response.read())
            self.assertEqual(listing["targetPlatforms"], {"mac": "macos", "ipad": "ipados"})
            with urlopen(base + "/viewer.css") as response:
                css = response.read().decode("utf-8")
            self.assertIn(".device.mac", css)
            self.assertIn(".device.ipad", css)
        finally:
            server.shutdown()
            server.server_close()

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


    def test_chat_mode_and_proposals_require_origin_host_and_confirmation(self):
        self.workspace.config["chat"] = {"agent": "fake", "readOnlyCommand": support.FAKE_READ_ONLY_AGENT}
        self.workspace.save()
        self.archive.chat = SideChat(self.workspace.directory)  # Ask-only workspace, no Operate command.
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.archive = self.archive
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host = f"127.0.0.1:{server.server_port}"
        base = "http://" + host
        mode, apply, reject = "/api/chat/mode", "/api/chat/proposals/apply", "/api/chat/proposals/reject"
        session = self.workspace.main["session"]
        final_catalog = json.dumps(dict(support.CATALOG, title="Changed after approval"))

        def post(path, data, **overrides):
            headers = dict(Origin=base, Host=host, **{"Content-Type": "application/json"})
            headers.update(overrides)
            headers = {key: value for key, value in headers.items() if value is not None}
            with urlopen(Request(base + path, data=json.dumps(data).encode(), headers=headers)) as response:
                return json.loads(response.read())

        def refused(code, path, data, **headers):
            with self.assertRaises(HTTPError) as err:
                post(path, data, **headers)
            self.addCleanup(err.exception.close)
            self.assertEqual(err.exception.code, code)

        try:
            with urlopen(base + "/api/chat") as response:
                state = json.loads(response.read())
            self.assertEqual((state["mode"], state["configured"], state["askAvailable"], state["operateAvailable"]), ("ask", True, True, False))
            turn = post("/api/chat", {"text": json.dumps({"answer": proposal_text(
                proposal_change("catalog.json", final_catalog), proposal_change("pack/reject.py"))})})["message"]
            support.wait_for(lambda: not self.archive.chat.state()["busy"])
            with urlopen(base + "/api/chat") as response:
                answer = json.loads(response.read())["messages"][-1]
            self.assertEqual(answer["context"]["mode"], "ask")
            catalog, rejected = answer["proposals"]["changes"]
            apply_body = {"turn": turn, "change": catalog["id"], "catalogConfirmed": True}
            reject_body = {"turn": turn, "change": rejected["id"]}
            mode_body = {"mode": "operate", "confirmed": True}
            for headers in ({"Origin": None}, {"Origin": "https://unrelated.invalid"}, {"Host": "unrelated.invalid"}):
                for route, body in ((mode, mode_body), (apply, apply_body), (reject, reject_body)):
                    with self.subTest(headers=headers, route=route):
                        refused(403, route, body, **headers)
            refused(400, mode, dict(mode_body, confirmed=False))
            refused(400, apply, dict(apply_body, catalogConfirmed=False))
            refused(400, apply, dict(apply_body, content="Request-supplied replacement is not allowed"))
            self.assertEqual(handoff.items(session), [])
            self.assertEqual(json.loads(self.workspace.catalog.read_text()), support.CATALOG)
            self.assertNotIn("mode", json.loads(self.workspace.config_path.read_text())["chat"])

            post("/api/chat", {"text": json.dumps({"sleep": 30})})
            refused(409, mode, mode_body)
            refused(409, apply, apply_body)
            post("/api/chat/stop", {})
            support.wait_for(lambda: not self.archive.chat.state()["busy"])

            external = self.workspace.runs/"external-headless"
            external.mkdir()
            log = external/"events.jsonl"
            log.write_text(json.dumps({"kind": "run", "pid": os.getpid(), "mode": "headless"}) + "\n")
            # An archived PID can belong to this process, not an active runner.
            refused(400, "/api/stop", {})
            refused(409, "/api/stop", {"run": external.name})
            refused(409, "/api/skip-repair", {"run": external.name, "repair": "a" * 32})
            with log.open("a") as events:
                events.write(json.dumps({"kind": "end", "detail": "Completed"}) + "\n")

            # Run the real CLI launcher in another process, with a runner that pauses at both boundaries.
            with tempfile.TemporaryDirectory(dir=support.SANDBOX) as folder:
                fixture = Path(folder)
                runner = fixture/"external_runner.py"
                runner.write_text('''import json, os, sys, time
from pathlib import Path
import simulator_lock

fixture = Path(__file__).parent

def pause(stage):
    (fixture/(stage + '.waiting')).touch()
    for _ in range(300):
        if (fixture/(stage + '.continue')).exists():
            return
        time.sleep(0.05)
    sys.exit('timed out waiting for ' + stage)

if sys.argv[1:] == ['--list']:
    pause('validate')
    print('A1 Open settings')
else:
    pause('startup')
    with (Path(os.environ['RUN_DIR'])/'events.jsonl').open('w') as log:
        assert simulator_lock.acquire(['macos-ui'])
        log.write(json.dumps({'kind':'run', 'pid':os.getpid(), 'mode':'native'}) + '\\n')
        log.write(json.dumps({'kind':'end', 'detail':'Completed'}) + '\\n')
        log.flush()
        try:
            pause('cleanup')
        finally:
            simulator_lock.release(['macos-ui'])
''')
                (fixture/"sitecustomize.py").write_text(
                    f"import sys\nsys.path.insert(0, {str(support.ROOT/'engine'/'viewer')!r})\n"
                    f"import server\nserver.RUNNER = [sys.executable, {str(runner)!r}]\n")
                launcher = subprocess.Popen([sys.executable, str(support.ROOT/"bin"/"companion"), "run",
                                             str(self.workspace.directory), "--all"], env=dict(os.environ, PYTHONPATH=folder),
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    for stage in ("validate", "startup", "cleanup"):
                        support.wait_for((fixture/(stage + ".waiting")).exists, 10)
                        with self.subTest(external_run_stage=stage):
                            with urlopen(base + "/api/runs") as response:
                                listing = json.loads(response.read())
                            self.assertTrue(listing["busy"])
                            self.assertEqual(listing["stoppable"], stage == "startup")
                            refused(409, mode, mode_body)
                            refused(409, apply, apply_body)
                            self.assertEqual(json.loads(self.workspace.catalog.read_text()), support.CATALOG)
                            self.assertNotIn("mode", json.loads(self.workspace.config_path.read_text())["chat"])
                        (fixture/(stage + ".continue")).touch()
                    stdout, stderr = launcher.communicate(timeout=10)
                    self.assertEqual(launcher.returncode, 0, stderr or stdout)
                    with urlopen(base + "/api/runs") as response:
                        self.assertFalse(json.loads(response.read())["busy"])
                finally:
                    for stage in ("validate", "startup", "cleanup"):
                        (fixture/(stage + ".continue")).touch()
                    launcher.communicate(timeout=10)
            self.assertEqual(post(mode, mode_body), {"mode": "operate"})
            self.assertEqual(json.loads(self.workspace.config_path.read_text())["chat"]["mode"], "operate")
            self.assertEqual(post(reject, reject_body), {"status": "rejected"})
            self.assertFalse((self.workspace.directory/"pack"/"reject.py").exists())
            self.assertEqual(post(apply, apply_body), {"status": "applied"})
            self.assertEqual(self.workspace.catalog.read_text(), final_catalog)
            self.assertEqual([item["kind"] for item in handoff.items(session)], ["companion-change"])
            refused(409, apply, apply_body)
        finally:
            if self.archive.chat.turn:
                try:
                    self.archive.chat.stop()
                except RuntimeError:
                    pass
                support.wait_for(lambda: not self.archive.chat.state()["busy"])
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

    def test_new_defaults_to_ask_without_a_read_only_adapter(self):
        project = support.repository()
        result = self.run_cli("new", "default-mode", "--agent", "agy", "--project", str(project))
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads((Path(result.stdout.strip())/"companion.json").read_text())
        self.assertEqual(config["chat"]["mode"], "ask")
        self.assertFalse(config["chat"].get("operateConfirmed"))
        self.assertFalse(config.get("autoPrepare"))

    def test_new_pack_starts_from_the_template(self):
        created = self.run_cli("new-pack", "example-pack")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertTrue((Path(created.stdout.strip())/"step.py").is_file())


class ScreenEvidenceSummaryTests(unittest.TestCase):
    def test_summarize_tree_and_fingerprint_detect_overlays_and_localized_labels(self):
        snapshot = "\n".join([
            "Element subtree:",
            "  Window (Main), 0x01, {{0.0, 0.0}, {466.0, 678.0}}",
            "    Button, 0x02, {{396.0, 594.0}, {44.0, 58.0}}, label: '资料'",
            "    Other, 0x03, {{0.0, 0.0}, {466.0, 678.0}}, identifier: 'PopoverDismissRegion', label: '关闭弹出式窗口'",
            "    Popover, 0x04, {{70.0, 130.0}, {242.0, 59.0}}",
            "      StaticText, 0x05, {{70.0, 130.0}, {242.0, 46.0}}, identifier: 'TipView', label: '向右滑动可从数据看板忽略新活动'",
            "    Button, 0x06, {{600.0, 100.0}, {40.0, 40.0}}, label: 'OffScreen'",
        ])
        summary = screen_evidence.summarize_tree(snapshot)
        self.assertIn("Windows: {{0,0},{466,678}}", summary)
        self.assertIn("Overlays detected:", summary)
        self.assertIn("PopoverDismissRegion", summary)
        self.assertIn("label='资料'", summary)
        self.assertNotIn("OffScreen", summary)
        fp1 = screen_evidence.screen_fingerprint(snapshot)
        self.assertEqual(len(fp1), 16)
        self.assertEqual(fp1, screen_evidence.screen_fingerprint(snapshot))
        self.assertEqual(screen_evidence.summarize_tree("no windows"), "No readable foreground window bounds in snapshot.")
        self.assertEqual(screen_evidence.screen_fingerprint("no windows"), "no-window")

    def test_value_markers_match_focused_web_controls(self):
        snapshot = "\n".join([
            "Element subtree:",
            "  Window (Main), 0x01, {{0.0, 0.0}, {402.0, 874.0}}",
            "    Switch, 0x02, {{31.0, 265.0}, {296.0, 45.0}}, label: 'Phone', value: 1, Focused",
            "    Other, 0x03, {{30.0, 242.0}, {342.0, 7.0}}, label: 'Packing progress', value: 1.00, Focused",
        ])
        areas = screen_evidence.foreground_areas(snapshot)
        self.assertTrue(screen_evidence.layout_matches(areas, [[{"role": "Switch", "label": "Phone", "value": "1"}]]))
        self.assertTrue(screen_evidence.layout_matches(areas, [[{"label": "Packing progress", "value": "1.00"}]]))


class StopRunTests(unittest.TestCase):
    def test_each_run_needs_its_own_agent_repair_opt_in(self):
        workspace, _, _ = support.workspace()
        workspace.config["autoPrepare"] = True
        workspace.save()
        with mock.patch.dict(os.environ, {"COMPANION_AUTO_PREPARE": "1"}):
            archive = Archive(workspace)
        with mock.patch("server.subprocess.Popen") as spawn:
            spawn.return_value.poll.return_value = 0
            archive.start("A1")
            self.assertEqual(spawn.call_args.kwargs["env"]["COMPANION_AUTO_PREPARE"], "0")
            archive.start("A1", agent_repair=True)
            self.assertEqual(spawn.call_args.kwargs["env"]["COMPANION_AUTO_PREPARE"], "1")

    def test_catalog_listing_does_not_inherit_input_reserved_for_the_runner(self):
        workspace, _, _ = support.workspace()
        runtime = {"COMPANION_INPUT_DEMO": "disposable-value"}
        with mock.patch.dict(os.environ, runtime), mock.patch("server.subprocess.run", wraps=subprocess.run) as listing:
            archive = Archive(workspace, runtime_inputs=runtime)
        self.assertNotIn("COMPANION_INPUT_DEMO", listing.call_args.kwargs["env"])
        with mock.patch("server.subprocess.Popen") as spawn:
            archive.start("A1")
        self.assertEqual(spawn.call_args.kwargs["env"]["COMPANION_INPUT_DEMO"], "disposable-value")

    def test_pending_stop_does_not_cancel_a_teardown_child(self):
        directory = Path(tempfile.mkdtemp(dir=support.SANDBOX))
        (directory/flow_runner.workspaces.STOP_REQUEST).touch()
        with flow_runner._install_stop_handlers(directory):
            with self.assertRaises(flow_runner.RunStopped):
                flow_runner.check_stopped()
            with mock.patch.object(flow_runner, "_in_cleanup", True):
                result = flow_runner.run_child([sys.executable, "-c", "print('teardown completed')"])
            self.assertEqual(result.stdout.strip(), "teardown completed")

    def test_cancellation_terminates_child_that_outlives_group_leader(self):
        directory = Path(tempfile.mkdtemp(dir=support.SANDBOX))
        descendant = []

        def stop_when_ready(line):
            descendant.append(int(line))
            (directory/flow_runner.workspaces.STOP_REQUEST).touch()

        def alive():
            result = subprocess.run(["ps", "-p", str(descendant[0]), "-o", "state="], capture_output=True, text=True)
            state = result.stdout.strip()
            return bool(state and not state.startswith("Z"))

        child = "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpid(), flush=True); time.sleep(30)"
        leader = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
        try:
            with flow_runner._install_stop_handlers(directory), self.assertRaises(flow_runner.RunStopped):
                flow_runner.run_child([sys.executable, "-c", leader], on_line=stop_when_ready, timeout=8)
            self.assertTrue(descendant, "fixture never started the same-group child")
            support.wait_for(lambda: not alive(), 2)
        finally:
            if descendant and alive():
                os.kill(descendant[0], signal.SIGKILL)

    def test_stop_endpoint_cancels_active_run_cleanly_and_rejects_when_idle(self):
        case = dict(support.CATALOG["cases"]["A1"], method="headless")
        case.pop("steps")
        plan = {
            "title": "Stoppable suite",
            "cases": {
                "C1": dict(case, title="Slow first case"),
                "C2": dict(case, title="Second case"),
            },
        }
        workspace, _, _ = support.workspace(plan)
        workspace.config["pack"] = str(workspace.directory/"pack")
        workspace.pack.mkdir()
        started_flag = workspace.directory/"c1.started"
        (workspace.pack/"headless.py").write_text(
            "import pathlib, signal, sys, time\n"
            f"pathlib.Path({str(started_flag)!r}).write_text('1')\n"
            "time.sleep(30)\n"
        )
        workspace.save()

        archive = Archive(workspace)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.archive = archive
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        headers = {"Origin": base, "Host": f"127.0.0.1:{server.server_port}", "Content-Type": "application/json"}
        try:
            with self.assertRaises(HTTPError) as idle_err:
                urlopen(Request(base + "/api/stop", data=b'{"run":"old-run"}', headers=headers, method="POST"))
            self.assertEqual(idle_err.exception.code, 409)
            idle_err.exception.close()

            with urlopen(Request(base + "/api/start", data=b'{"scope":"all"}', headers=headers, method="POST")) as resp:
                run_name = json.loads(resp.read())["run"]
            support.wait_for(started_flag.is_file, 10)
            with urlopen(base + "/api/runs") as resp:
                listing = json.loads(resp.read())
            self.assertTrue(listing["stoppable"])
            self.assertEqual(listing["activeRun"], run_name)
            with self.assertRaises(HTTPError) as stale:
                urlopen(Request(base + "/api/stop", data=b'{"run":"old-run"}', headers=headers, method="POST"))
            self.assertEqual(stale.exception.code, 409)
            stale.exception.close()
            self.assertFalse((workspace.runs/run_name/flow_runner.workspaces.STOP_REQUEST).exists())

            stop = json.dumps({"run": run_name}).encode()
            with urlopen(Request(base + "/api/stop", data=stop, headers=headers, method="POST")) as resp:
                self.assertTrue(json.loads(resp.read())["stopped"])

            exit_code = archive.running.wait(timeout=10)
            self.assertEqual(exit_code, 1)
            events = [json.loads(line) for line in (workspace.runs/run_name/"events.jsonl").read_text().splitlines()]
            self.assertEqual(events[-1]["kind"], "end")
            self.assertEqual(events[-1]["detail"], "Stopped")
            results = {e["case"]: e["status"] for e in events if e["kind"] == "result"}
            self.assertEqual(results, {"C1": "NOT_RUN", "C2": "NOT_RUN"})
            self.assertTrue((workspace.runs/run_name/"report.md").is_file())
            with urlopen(base + "/api/runs") as resp:
                after_listing = json.loads(resp.read())
            self.assertFalse(after_listing["stoppable"])
            self.assertFalse(after_listing["busy"])
        finally:
            if archive.running and archive.running.poll() is None:
                archive.running.kill()
                archive.running.wait(timeout=5)
            server.shutdown()
            server.server_close()


class ScenarioBuilderExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=support.SANDBOX, prefix="sb-test-"))
        self.scripts_dir = self.tmp/"scripts"
        self.scripts_dir.mkdir()
        self.state_file = self.tmp/"driver_state.json"
        self.agent_count = self.tmp/"agent_count.txt"
        self.agent_count.write_text("0")

        (self.scripts_dir/"ready-drivers.sh").write_text("#!/bin/bash\nexit 0\n")
        (self.scripts_dir/"ready-drivers.sh").chmod(0o755)
        (self.scripts_dir/"shot.sh").write_text(
            f"#!{sys.executable}\nimport base64, pathlib, sys\n"
            "png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+pZ1kAAAAASUVORK5CYII=')\n"
            "pathlib.Path(sys.argv[2]).write_bytes(png)\n"
        )
        (self.scripts_dir/"shot.sh").chmod(0o755)
        (self.scripts_dir/"drive.sh").write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "side, raw = sys.argv[1], sys.argv[2]\n"
            "cmd = json.load(sys.stdin) if raw == '-' else json.loads(raw)\n"
            "if cmd['action'] == 'type':\n"
            "    assert raw == '-' and all(not name.startswith('COMPANION_INPUT_') for name in os.environ)\n"
            f"state_path = pathlib.Path({str(self.state_file)!r})\n"
            "state = json.loads(state_path.read_text())\n"
            "state.setdefault('calls', []).append({'side': side, 'cmd': cmd})\n"
            "action = cmd.get('action')\n"
            "if action == 'activate' and state.get('activate_tree'):\n"
            "    state['tree'] = state['activate_tree']\n"
            "state_path.write_text(json.dumps(state))\n"
            "if action == 'tree':\n"
            "    tree_file = state_path.parent / 'current_tree.txt'\n"
            "    tree_file.write_text(state['tree'])\n"
            "    print(json.dumps({'ok': True, 'message': 'tree written', 'file': str(tree_file)}))\n"
            "elif state.get('reject_tap') and action == 'tap':\n"
            "    print(json.dumps({'ok': False, 'message': state['reject_tap']}))\n"
            "elif action == 'exists':\n"
            "    needle = cmd.get('label') or cmd.get('identifier') or cmd.get('contains') or ''\n"
            "    found = needle in state['tree']\n"
            "    print(json.dumps({'ok': True, 'message': 'true' if found else 'false'}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'message': 'ok'}))\n"
        )
        (self.scripts_dir/"drive.sh").chmod(0o755)

        self.agent_script = self.tmp/"fake_prepare_agent.py"
        self.agent_script.write_text(
            "import json, os, pathlib, re, sys\n"
            f"state_path = pathlib.Path({str(self.state_file)!r})\n"
            f"count_path = pathlib.Path({str(self.agent_count)!r})\n"
            "count_path.write_text(str(int(count_path.read_text()) + 1))\n"
            "assert all(not name.startswith('COMPANION_INPUT_') for name in os.environ)\n"
            "prompt = sys.argv[-1]\n"
            "ctx_match = re.search(r'First read (\\S+?),', prompt)\n"
            "assert ctx_match, prompt\n"
            "ctx_text = pathlib.Path(ctx_match.group(1)).read_text()\n"
            "state = json.loads(state_path.read_text())\n"
            "assert state.get('expect_in_context', '') in ctx_text\n"
            "if state.get('mutate_repo_file'):\n"
            "    p = pathlib.Path(state['mutate_repo_file'])\n"
            "    p.write_text('dirty edit from scenario builder\\n')\n"
            "if state.get('agent_ready_tree'):\n"
            "    state['tree'] = state['agent_ready_tree']\n"
            "    state_path.write_text(json.dumps(state))\n"
            "result = {\n"
            "    'status': state.get('agent_status', 'ready'),\n"
            "    'summary': state.get('agent_summary', 'Navigated to target state.'),\n"
            "    'actions': ['Signed out to welcome screen'],\n"
            "}\n"
            "pathlib.Path(os.environ['COMPANION_PREPARE_RESULT']).write_text(json.dumps(result))\n"
        )

    @staticmethod
    def tree(*labels):
        lines = ["Element subtree:", "  Window (Main), 0x01, {{0.0, 0.0}, {400.0, 800.0}}"]
        for idx, label in enumerate(labels, 2):
            lines.append(f"    Button, 0x0{idx}, {{{{20.0, {idx * 30}.0}}, {{120.0, 24.0}}}}, label: '{label}'")
        return "\n".join(lines)

    def _run_plan(self, plan, *, auto_prepare=True, pack_files=None, runtime_inputs=None):
        workspace, _, project = support.workspace(plan)
        workspace.config["simulators"] = {"phone": "PHONE-1"}
        workspace.config["chat"] = {"agent": "fake", "command": [sys.executable, str(self.agent_script), "{prompt}"]}
        if auto_prepare:
            workspace.config["autoPrepare"] = True
        if pack_files:
            workspace.config["pack"] = str(workspace.directory/"pack")
            workspace.pack.mkdir(exist_ok=True)
            for name, content in pack_files.items():
                (workspace.pack/name).write_text(content)
        workspace.save()
        if pack_files and "navigation.json" in pack_files:
            flow_runner.apply_pack_navigation(plan, workspace.pack_layers)

        run_dir = workspace.runs/"run-1"
        run_dir.mkdir()
        devices_json = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-18-0": [
            {"udid": "PHONE-1", "state": "Booted", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-15"}
        ]}})
        with mock.patch.object(flow_runner, "SCRIPTS", self.scripts_dir), \
             mock.patch.object(flow_runner, "simctl", return_value=devices_json), \
             (run_dir/flow_runner.workspaces.RUNNER_LOCK).open("xb") as lifetime:
            fcntl.flock(lifetime, fcntl.LOCK_EX)
            exit_code = flow_runner.execute(plan, list(plan["cases"]), run_dir, workspace, runtime_inputs=runtime_inputs)
        events = [json.loads(line) for line in (run_dir/"events.jsonl").read_text().splitlines()]
        results = {e["case"]: (e["status"], e["detail"]) for e in events if e["kind"] == "result"}
        return exit_code, run_dir, results, project

    def test_runtime_input_reaches_the_driver_without_entering_run_evidence(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Settings")}))
        plan = json.loads(json.dumps(support.CATALOG))
        command = {"on": "phone", "action": "type", "textEnv": "COMPANION_INPUT_DEMO_TEST_SECRET"}
        plan["cases"]["A1"]["steps"][0]["commands"] = [command]
        flow_runner.validate(plan)
        runtime = {command["textEnv"]: "input-sentinel-42"}
        with mock.patch.dict(os.environ, runtime):
            code, directory, results, _ = self._run_plan(plan, auto_prepare=False, runtime_inputs=runtime)
        self.assertEqual((code, results["A1"][0]), (0, "PASS"))
        self.assertIn({"side": "phone", "cmd": {"action": "type", "text": "input-sentinel-42"}},
                      json.loads(self.state_file.read_text())["calls"])
        for name in ("events.jsonl", "catalog.snapshot.json", "report.md"):
            self.assertNotIn("input-sentinel-42", (directory/name).read_text())

    def test_runtime_input_must_use_the_reserved_environment_namespace(self):
        plan = json.loads(json.dumps(support.CATALOG))
        plan["cases"]["A1"]["steps"][0]["commands"] = [{"on": "phone", "action": "type", "textEnv": "OTHER_PASSWORD"}]
        with self.assertRaisesRegex(ValueError, "COMPANION_INPUT_"):
            flow_runner.validate(plan)

    def test_run_boots_selected_simulators_before_attaching_drivers(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Settings")}))
        plan = json.loads(json.dumps(support.CATALOG))
        with mock.patch.dict(os.environ, {"COMPANION_BOOT_SIMULATORS": "1"}), \
             mock.patch.object(flow_runner.simulator_boot, "ensure_booted") as boot:
            code, _, results, _ = self._run_plan(plan)
        self.assertEqual((code, results["A1"][0]), (0, "PASS"))
        boot.assert_called_once()
        self.assertIn("phone", boot.call_args.args[0])

    def test_stop_during_simulator_boot_wait_does_not_attach_driver(self):
        plan = json.loads(json.dumps(support.CATALOG))

        def boot(targets, *, emit, run_fn, sleep_fn):
            (flow_runner._run_directory/flow_runner.workspaces.STOP_REQUEST).touch()
            sleep_fn(1)

        with mock.patch.dict(os.environ, {"COMPANION_BOOT_SIMULATORS": "1"}), \
             mock.patch.object(flow_runner.simulator_boot, "ensure_booted", side_effect=boot), \
             mock.patch.object(flow_runner, "driver_connection") as attach:
            code, directory, results, _ = self._run_plan(plan)
        self.assertEqual((code, results["A1"][0]), (1, "NOT_RUN"))
        self.assertIn("Stopped", (directory/"report.md").read_text())
        attach.assert_not_called()

    def test_procedure_setup_clears_known_covering_before_reporting_external_block(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Card"), "reject_tap": "element not found"}))
        plan = json.loads(json.dumps(support.CATALOG))
        setup = {"id": "prepare", "setup": True, "action": "Prepare device", "expected": "Device is ready",
                 "procedure": "require-device", "clearCoverings": ["phone"]}
        plan["cases"]["A1"]["steps"].insert(0, setup)
        navigation = {"phone": {"coverings": [
            {"from": "Test card", "layouts": [[{"label": "Card"}]], "procedure": "dismiss-card"}
        ]}}
        step_script = (
            "import json, os, pathlib, sys\n"
            f"path = pathlib.Path({str(self.state_file)!r})\n"
            "state = json.loads(path.read_text())\n"
            "if sys.argv[1] == 'dismiss-card':\n"
            "    assert os.environ['COMPANION_COVERING_SIDE'] == 'phone'\n"
            f"    state['tree'] = {self.tree('Map')!r}\n"
            "    path.write_text(json.dumps(state))\n"
            "else:\n"
            "    assert 'Card' not in state['tree']\n"
            "    print('COMPANION_EXTERNAL[hardware] Device controls unavailable.')\n"
            "    sys.exit(5)\n"
        )
        code, directory, results, _ = self._run_plan(plan, pack_files={"navigation.json": json.dumps(navigation), "step.py": step_script})
        self.assertEqual((code, results["A1"]), (1, ("BLOCKED", "Device controls unavailable.")))
        self.assertEqual(self.agent_count.read_text(), "0")
        self.assertIn("verified that the known coverings cleared", (directory/"events.jsonl").read_text())
        self.assertTrue((directory/"A1+prepare+phone.png").is_file())

    def test_teardown_runs_after_a_blocked_case_and_leaves_its_scene_behind(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Home")}))
        plan = json.loads(json.dumps(support.CATALOG))
        plan["cases"]["A1"].update(
            steps=[{"id": "prep", "setup": True, "readiness": {"routes": []},
                    "action": "Ensure Settings", "expected": "Settings visible",
                    "checks": [{"on": "phone", "screen": "Settings", "within": 0,
                                "layouts": [[{"role": "Button", "label": "Settings"}]]}]}],
            teardown=[{"id": "reset", "action": "Reset the disposable scene",
                       "expected": "The scene is back to a clean start", "procedure": "reset-scene"}],
        )
        step_script = (
            "import json, pathlib, sys\n"
            f"path = pathlib.Path({str(self.state_file)!r})\n"
            "state = json.loads(path.read_text())\n"
            f"state['tree'] = {self.tree('Settings')!r}\n"
            "path.write_text(json.dumps(state))\n"
            "print('Reset the disposable scene.')\n"
        )
        code, directory, results, _ = self._run_plan(plan, auto_prepare=False, pack_files={"step.py": step_script})
        self.assertEqual((code, results["A1"][0]), (1, "BLOCKED"))
        self.assertEqual(json.loads(self.state_file.read_text())["tree"], self.tree("Settings"))
        events = [json.loads(line) for line in (directory/"events.jsonl").read_text().splitlines()]
        cleanup = [event for event in events if event.get("kind") == "observed" and event.get("phase") == "cleanup"]
        self.assertEqual([event["step"] for event in cleanup], ["reset", "reset"])
        self.assertIn("Teardown complete: Reset the disposable scene.", cleanup[-1]["detail"])

    def test_teardown_failure_is_recorded_without_changing_the_verdict(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Settings")}))
        plan = json.loads(json.dumps(support.CATALOG))
        plan["cases"]["A1"]["teardown"] = [{"id": "reset", "action": "Reset the disposable scene",
                                            "expected": "The scene is back to a clean start", "procedure": "reset-scene"}]
        code, directory, results, _ = self._run_plan(plan, auto_prepare=False, pack_files={"step.py": (
            "print('The disposable scene could not be reset.')\n"
            "raise SystemExit(1)\n"
        )})
        self.assertEqual((code, results["A1"][0]), (0, "PASS"))
        self.assertIn("Teardown failed: The disposable scene could not be reset.", (directory/"events.jsonl").read_text())

    def test_only_a_declared_external_scope_skips_scene_repair(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Home"), "agent_ready_tree": self.tree("Settings")}))
        plan = json.loads(json.dumps(support.CATALOG))
        plan["cases"]["A1"] = {
            "group": "G", "title": "Scene", "precondition": "App installed", "action": "Ensure Settings",
            "expected": "Settings visible", "source": "Spec", "basis": "confirmed", "method": "simulator",
            "steps": [{"id": "prep", "setup": True, "procedure": "require-scene",
                       "action": "Ensure Settings", "expected": "Settings visible"}],
        }
        plan["cases"]["A2"] = json.loads(json.dumps(plan["cases"]["A1"]))
        plan["cases"]["A2"]["steps"][0]["procedure"] = "require-external"
        step_script = (
            "import sys\n"
            "from packkit import ExternalPrerequisite, has, procedure, tree\n"
            "def main():\n"
            "    if sys.argv[1] == 'require-external':\n"
            "        raise ExternalPrerequisite('Device controls unavailable.', scope='hardware')\n"
            "    if has(tree('phone'), 'Settings'):\n"
            "        print('Settings visible.')\n"
            "        return\n"
            "    print('COMPANION_EXTERNAL[unknown] A recording is still active.')\n"
            "    sys.exit(5)\n"
            "procedure(main)\n"
        )
        code, directory, results, _ = self._run_plan(plan, pack_files={"step.py": step_script})
        self.assertEqual((code, results["A1"][0], results["A2"][0]), (1, "PASS", "BLOCKED"))
        self.assertEqual(self.agent_count.read_text(), "1")
        self.assertEqual(results["A2"][1], "Device controls unavailable.")
        self.assertIn("External prerequisite (hardware) unavailable", (directory/"events.jsonl").read_text())

    def test_teardown_needs_a_named_pack_procedure(self):
        plan = json.loads(json.dumps(support.CATALOG))
        plan["cases"]["A1"]["teardown"] = [{"id": "reset", "action": "Reset", "expected": "Reset"}]
        with self.assertRaisesRegex(ValueError, "needs a unique id, action, expectation and pack procedure"):
            flow_runner.validate(plan)

    def test_missing_tap_reports_the_requested_selector_without_guessing(self):
        self.state_file.write_text(json.dumps({'tree': self.tree(''), 'reject_tap': 'element not found'}))
        plan = json.loads(json.dumps(support.CATALOG))
        plan['cases']['A1']['steps'][0]['commands'] = [
            {'on': 'phone', 'action': 'tap', 'role': 'Button', 'contains': 'Search'}]
        code, directory, results, _ = self._run_plan(plan, auto_prepare=False)
        self.assertEqual((code, results['A1'][0]), (1, 'BLOCKED'))
        report = (directory/'report.md').read_text()
        self.assertIn('tap Button contains ‘Search’', report)
        self.assertIn('element not found', report)
        calls = json.loads(self.state_file.read_text())['calls']
        self.assertEqual([c['cmd']['action'] for c in calls if c['cmd']['action'] in ('tap', 'click')], ['tap'])

    def test_skip_from_page_at_stage_start_does_not_launch_agent_or_skip_next_case(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Home"), "agent_ready_tree": self.tree("Settings")}))
        plan = json.loads(json.dumps(support.CATALOG))
        step = plan['cases']['A1']['steps'][0]
        step.pop('commands')
        step.update(setup=True, checks=[{'on': 'phone', 'screen': 'Settings', 'within': 0,
                                         'layouts': [[{'label': 'Settings'}]]}])
        plan['cases']['A2'] = plan['cases']['A1']
        append = timeline.append_event
        repairs = []

        def skip_first(directory, kind, case='', step='', **fields):
            append(directory, kind, case, step, **fields)
            if fields.get('stage') != 'agent-repair-start':
                return
            ws = flow_runner.workspaces.Workspace(directory.parent.parent)
            archive = Archive(ws)
            active = archive.listing()['repairing']
            self.assertEqual(active['case'], case)
            repairs.append(active['id'])
            if case == 'A1':
                self.assertTrue(archive.skip_repair(directory.name, active['id'])['skipped'])
            else:
                with self.assertRaisesRegex(RuntimeError, 'no longer in progress'):
                    archive.skip_repair(directory.name, repairs[0])

        with mock.patch.object(flow_runner, 'append_event', side_effect=skip_first), \
             mock.patch.dict(os.environ, {'COMPANION_INPUT_DEMO': 'disposable-test-input'}):
            _, _, results, _ = self._run_plan(plan)
        self.assertEqual(len(set(repairs)), 2)
        self.assertIn('skipped by the person', results['A1'][1])
        self.assertEqual([results[key][0] for key in ('A1', 'A2')], ['BLOCKED', 'PASS'])
        self.assertEqual(self.agent_count.read_text(), '1')

    def test_skip_during_final_repository_check_discards_ready_result(self):
        self.state_file.write_text(json.dumps({"tree": self.tree("Home"), "agent_ready_tree": self.tree("Settings")}))
        plan = json.loads(json.dumps(support.CATALOG))
        step = plan["cases"]["A1"]["steps"][0]
        step.pop("commands")
        step.update(setup=True, checks=[{"on": "phone", "screen": "Settings", "within": 0,
                                        "layouts": [[{"label": "Settings"}]]}])
        original = scenario_builder.sandbox.snapshot_repository
        accepted = []

        def snapshot(repository):
            state = original(repository)
            if self.agent_count.read_text() == "1":
                directory = flow_runner._run_directory
                archive = Archive(flow_runner.workspaces.Workspace(directory.parent.parent), defer_catalog=True)
                repair = archive.active_repair(directory.name)
                accepted.append(archive.skip_repair(directory.name, repair["id"]))
            return state

        with mock.patch.object(scenario_builder.sandbox, "snapshot_repository", side_effect=snapshot):
            code, directory, results, _ = self._run_plan(plan)
        self.assertEqual(len(accepted), 1)
        self.assertTrue(accepted[0]["skipped"])
        self.assertEqual((code, results["A1"][0]), (1, "BLOCKED"))
        self.assertIn("skipped by the person", results["A1"][1])
        self.assertNotIn("Re-verifying step", (directory/"events.jsonl").read_text())

    def test_skip_cancels_running_streamed_agent_not_runner(self):
        directory = Path(tempfile.mkdtemp(dir=support.SANDBOX))
        with flow_runner._install_stop_handlers(directory):
            repair_id = flow_runner._begin_prepare()
            try:
                proc = flow_runner.run_child([sys.executable, '-c', 'import time; print("ready", flush=True); time.sleep(20)'],
                                             on_line=lambda _: flow_runner.workspaces.settle_repair(directory, repair_id, "skip"),
                                             timeout=4)
            finally:
                skipped = flow_runner._end_prepare()
            self.assertTrue(skipped)
            self.assertEqual(proc.returncode, -signal.SIGTERM)
            flow_runner.check_stopped()

    def test_layout_timeout_reports_only_missing_markers_from_one_window(self):
        self.state_file.write_text(json.dumps({'tree': self.tree('Map tab selected')}))
        plan = json.loads(json.dumps(support.CATALOG))
        step = plan['cases']['A1']['steps'][0]
        del step['commands']
        step.update(setup=True, checks=[{'on': 'phone', 'screen': 'Map', 'within': 0, 'layouts': [
            [{'label': 'Map tab selected'}, {'label': '3D'}], [{'label': 'Other'}, {'label': 'Legend'}]]}])
        code, _, results, _ = self._run_plan(plan, auto_prepare=False)
        self.assertEqual((code, results['A1'][0]), (1, 'BLOCKED'))
        self.assertIn("{'label': '3D'}", results['A1'][1])
        self.assertNotIn('Map tab selected', results['A1'][1])
        self.assertNotIn('Legend', results['A1'][1])

    def test_setup_blocked_triggers_scenario_builder_and_re_verifies_to_pass(self):
        self.state_file.write_text(json.dumps({
            "tree": self.tree("主页", "资料"),
            "agent_ready_tree": self.tree("Continue with email", "Continue with Facebook"),
            "agent_status": "ready",
            "expect_in_context": "label='资料'",
        }))
        plan = {
            "title": "Auth flow",
            "targets": {"phone": "com.example.app"},
            "cases": {
                "AUTH-02": {
                    "group": "Auth", "title": "Email login", "precondition": "App is logged out.",
                    "action": "Open email login", "expected": "Email field visible",
                    "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [
                        {
                            "id": "on-welcome", "setup": True,
                            "readiness": {"routes": []},
                            "action": "Ensure logged-out welcome screen", "expected": "Welcome visible",
                            "checks": [{"on": "phone", "screen": "LoggedOutWelcome", "within": 0,
                                        "layouts": [[{"role": "Button", "label": "Continue with email"}]]}],
                        },
                        {
                            "id": "open-email", "action": "Tap Continue with email", "expected": "Visible",
                            "commands": [{"on": "phone", "action": "tap", "label": "Continue with email"}],
                            "checks": [{"on": "phone", "exists": True, "label": "Continue with email", "within": 1}],
                        },
                    ],
                },
            },
        }
        flow_runner.apply_pack_navigation(plan, None)
        code, run_dir, results, _ = self._run_plan(plan)
        self.assertEqual(code, 0)
        self.assertEqual(results["AUTH-02"][0], "PASS")
        self.assertEqual(int(self.agent_count.read_text()), 1)
        self.assertTrue((run_dir/"AUTH-02+on-welcome+prepare.log").is_file())

    def test_step0_blocked_procedure_triggers_prepare_while_fail_mismatch_does_not(self):
        self.state_file.write_text(json.dumps({
            "tree": self.tree("主页"),
            "agent_ready_tree": self.tree("Continue with email"),
            "agent_status": "ready",
            "expect_in_context": "Logged-out",
        }))
        plan = {
            "title": "Procedure cases",
            "targets": {"phone": "com.example.app"},
            "cases": {
                "AUTH-01": {
                    "group": "Auth", "title": "Onboarding", "precondition": "Logged-out welcome visible.",
                    "action": "Capture onboarding", "expected": "Slides captured",
                    "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [{
                        "id": "capture", "procedure": "check-welcome",
                        "action": "Verify welcome", "expected": "Welcome visible",
                    }],
                },
                "AUTH-FAIL": {
                    "group": "Auth", "title": "Fail case", "precondition": "Logged-out welcome visible.",
                    "action": "Check mismatch", "expected": "Mismatch fails immediately",
                    "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [{
                        "id": "check", "procedure": "always-mismatch",
                        "action": "Run mismatch", "expected": "Wrong UI",
                    }],
                },
            },
        }
        step_py = (
            "import sys\n"
            "from packkit import Blocked, Mismatch, has, procedure, tree\n"
            "def main():\n"
            "    name = sys.argv[1]\n"
            "    if name == 'always-mismatch':\n"
            "        raise Mismatch('Wrong layout detected.')\n"
            "    if not has(tree('phone'), 'Continue with email'):\n"
            "        raise Blocked('Welcome not visible.')\n"
            "procedure(main)\n"
        )
        code, _, results, _ = self._run_plan(plan, pack_files={"step.py": step_py})
        self.assertEqual(code, 1)
        self.assertEqual(results["AUTH-01"][0], "PASS")
        self.assertEqual(results["AUTH-FAIL"][0], "FAIL")
        self.assertEqual(int(self.agent_count.read_text()), 1)

    def test_blocked_prepare_deduplicates_identical_screen_and_honors_opt_out(self):
        self.state_file.write_text(json.dumps({
            "tree": self.tree("主页"),
            "agent_status": "blocked",
            "agent_summary": "Missing test account credentials.",
        }))
        case_def = {
            "group": "Auth", "title": "Needs welcome", "precondition": "Logged out.",
            "action": "Check", "expected": "Ready", "source": "Spec", "basis": "confirmed", "method": "simulator",
            "steps": [{
                "id": "on-welcome", "setup": True, "readiness": {"routes": []},
                "action": "Ensure welcome", "expected": "Welcome visible",
                "checks": [{"on": "phone", "screen": "LoggedOutWelcome", "within": 0,
                            "layouts": [[{"role": "Button", "label": "Continue with email"}]]}],
            }],
        }
        plan = {"title": "Blocked dedup", "targets": {"phone": "com.example.app"},
                "cases": {"C1": case_def, "C2": dict(case_def, title="Same goal")}}
        flow_runner.apply_pack_navigation(plan, None)
        code, run_dir, results, _ = self._run_plan(plan)
        self.assertEqual(code, 1)
        self.assertEqual(results["C1"][0], "BLOCKED")
        self.assertEqual(results["C2"][0], "BLOCKED")
        self.assertIn("Missing test account credentials.", results["C1"][1])
        self.assertIn("Missing test account credentials.", results["C2"][1])
        self.assertEqual(int(self.agent_count.read_text()), 1)
        self.assertTrue((run_dir/"C1+on-welcome+phone.tree.txt").is_file())

        # Without explicit opt-in, the blocked case does not launch the configured agent.
        self.agent_count.write_text("0")
        plan_opt_out = {"title": "Opt out", "targets": {"phone": "com.example.app"}, "cases": {"C1": case_def}}
        flow_runner.apply_pack_navigation(plan_opt_out, None)
        self._run_plan(plan_opt_out, auto_prepare=False)
        self.assertEqual(int(self.agent_count.read_text()), 0)

    def test_auto_activate_recovers_empty_window_tree_without_invoking_agent(self):
        self.state_file.write_text(json.dumps({
            "tree": "Element subtree:\n  Application, 0x01",
            "activate_tree": self.tree("Settings"),
        }))
        plan = {
            "title": "Auto activate",
            "targets": {"phone": "com.example.app"},
            "cases": {
                "A1": {
                    "group": "G", "title": "Settings", "precondition": "App installed",
                    "action": "Check Settings", "expected": "Visible",
                    "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [{
                        "id": "home", "setup": True, "readiness": {"routes": []},
                        "action": "Ensure home", "expected": "Settings visible",
                        "checks": [{"on": "phone", "screen": "Home", "within": 2,
                                    "layouts": [[{"role": "Button", "label": "Settings"}]]}],
                    }],
                },
            },
        }
        flow_runner.apply_pack_navigation(plan, None)
        code, _, results, _ = self._run_plan(plan)
        self.assertEqual(code, 0)
        self.assertEqual(results["A1"][0], "PASS")
        self.assertEqual(int(self.agent_count.read_text()), 0)
        calls = json.loads(self.state_file.read_text())["calls"]
        self.assertTrue(any(c["cmd"].get("action") == "activate" for c in calls))

    def test_scenario_builder_subprocess_cannot_write_the_repository(self):
        plan = {
            "title": "Repo guard",
            "targets": {"phone": "com.example.app"},
            "cases": {
                "R1": {
                    "group": "G", "title": "Repo guard", "precondition": "Clean",
                    "action": "Setup", "expected": "Ready",
                    "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [{
                        "id": "prep", "setup": True, "readiness": {"routes": []},
                        "action": "Prepare", "expected": "Ready",
                        "checks": [{"on": "phone", "screen": "ReadyScreen", "within": 0,
                                    "layouts": [[{"role": "Button", "label": "Ready"}]]}],
                    }],
                },
            },
        }
        flow_runner.apply_pack_navigation(plan, None)
        workspace, _, project = support.workspace(plan)
        readme = project/"README.md"
        self.state_file.write_text(json.dumps({
            "tree": self.tree("Other"),
            "agent_ready_tree": self.tree("Ready"),
            "agent_status": "ready",
            "mutate_repo_file": str(readme),
        }))
        workspace.config["simulators"] = {"phone": "PHONE-1"}
        workspace.config["chat"] = {"agent": "fake", "command": [sys.executable, str(self.agent_script), "{prompt}"],
                                    "mode": "ask", "readOnlyCommand": support.FAKE_READ_ONLY_AGENT}
        workspace.config["autoPrepare"] = True
        workspace.save()
        run_dir = workspace.runs/"run-repo-guard"
        devices_json = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-18-0": [
            {"udid": "PHONE-1", "state": "Booted", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-15"}
        ]}})
        with mock.patch.object(flow_runner, "SCRIPTS", self.scripts_dir), \
             mock.patch.object(flow_runner, "simctl", return_value=devices_json):
            code = flow_runner.execute(plan, ["R1"], run_dir, workspace)
        self.assertEqual(code, 1)
        self.assertEqual(readme.read_text(), "project\n")
        self.assertIn("PermissionError", (run_dir/"R1+prep+prepare.log").read_text())


class LiveProgressStreamingTests(unittest.TestCase):
    def test_timeline_formatters_dedup_and_cli_trace_modes(self):
        self.assertIsNone(timeline.format_driver_command("phone", {"action": "stop"}))
        self.assertIsNone(timeline.format_driver_command("phone", {"action": "exists", "identifier": "companion-health-check"}))
        self.assertEqual(
            timeline.format_driver_command("phone", {"action": "tap", "role": "Button", "label": "Continue with email"}),
            "Phone · tap Button label ‘Continue with email’",
        )
        self.assertEqual(
            timeline.format_driver_command("phone", {"action": "type", "text": "hello world"}),
            "Phone · type [redacted]",
        )
        self.assertEqual(
            timeline.format_check({"on": "phone", "screen": "LoggedOutWelcome", "within": 15, "layouts": [[{"label": "x"}]]}),
            "Phone · screen ‘LoggedOutWelcome’ (within 15s)",
        )
        self.assertEqual(
            timeline.format_check({"on": "phone", "identifier": "sign-out", "exists": True, "within": 8}),
            "Phone · identifier ‘sign-out’ visible (within 8s)",
        )

        run_dir = Path(tempfile.mkdtemp(dir=support.SANDBOX, prefix="timeline-"))
        (run_dir/"events.jsonl").touch()
        self.assertTrue(timeline.append_unique_observed(run_dir, "C1", "s1", "Phone · read accessibility tree"))
        self.assertFalse(timeline.append_unique_observed(run_dir, "C1", "s1", "Phone · read accessibility tree"))
        self.assertTrue(timeline.append_unique_observed(run_dir, "C1", "s1", "Phone · tap Button label ‘Next’"))
        self.assertTrue(timeline.append_unique_observed(run_dir, "C1", "s1", "Phone · read accessibility tree"))

        subprocess.run(
            [sys.executable, str(support.ROOT/"engine"/"timeline.py"), "--drive", str(run_dir), "C1", "s1", "phone"],
            input='{"action":"swipe","direction":"left"}', text=True, check=True,
        )
        subprocess.run(
            [sys.executable, str(support.ROOT/"engine"/"timeline.py"), "--shot", str(run_dir), "C1", "s1", "phone",
             str(run_dir/"C1+s1+phone.png")],
            check=True,
        )
        events = [json.loads(line) for line in (run_dir/"events.jsonl").read_text().splitlines()]
        details = [(e.get("phase"), e["detail"]) for e in events]
        self.assertEqual(details, [
            ("driver", "Phone · read accessibility tree"),
            ("driver", "Phone · tap Button label ‘Next’"),
            ("driver", "Phone · read accessibility tree"),
            ("driver", "Phone · swipe left"),
            ("driver", "Phone · capture screenshot C1+s1+phone.png"),
        ])

    def test_run_child_on_line_streams_incrementally_and_enforces_timeout(self):
        lines_seen = []
        timestamps = []
        script = (
            "import sys, time\n"
            "print('first-line', flush=True)\n"
            "time.sleep(0.35)\n"
            "print('second-line', flush=True)\n"
        )
        flow_runner._stop_requested = False

        def on_line(line):
            lines_seen.append(line)
            timestamps.append(time.monotonic())

        res = flow_runner.run_child([sys.executable, "-c", script], merge_stderr=True, on_line=on_line)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(lines_seen, ["first-line", "second-line"])
        self.assertGreaterEqual(timestamps[1] - timestamps[0], 0.25)

        with self.assertRaises(subprocess.TimeoutExpired):
            flow_runner.run_child(
                [sys.executable, "-c", "import time; print('tick', flush=True); time.sleep(5)"],
                merge_stderr=True, timeout=0.25, on_line=lambda line: None,
            )

        def trigger_stop(_line):
            flow_runner._stop_requested = True

        try:
            with self.assertRaises(flow_runner.RunStopped):
                flow_runner.run_child(
                    [sys.executable, "-c", "import time; print('go', flush=True); time.sleep(5)"],
                    merge_stderr=True, on_line=trigger_stop,
                )
        finally:
            flow_runner._stop_requested = False

    def test_execute_and_headless_emit_live_phased_progress_and_trace_drive(self):
        # 1. Headless streaming
        h_case = dict(support.CATALOG["cases"]["A1"], method="headless")
        h_case.pop("steps")
        h_plan = {"title": "Headless stream", "cases": {"H1": h_case}}
        h_ws, _, _ = support.workspace(h_plan)
        h_ws.config["pack"] = str(h_ws.directory/"pack")
        h_ws.pack.mkdir()
        (h_ws.pack/"headless.py").write_text(
            "import sys\nprint('Building fixture index', flush=True)\nprint('Rendered surface checked', flush=True)\nsys.exit(0)\n"
        )
        h_run = h_ws.runs/"h-stream"
        self.assertEqual(flow_runner.execute_headless(h_plan, ["H1"], h_run, h_ws), 0)
        h_events = [json.loads(line) for line in (h_run/"events.jsonl").read_text().splitlines()]
        h_obs = [(e.get("phase"), e["detail"]) for e in h_events if e["kind"] == "observed"]
        self.assertIn(("action", "Running headless case ‘H1’…"), h_obs)
        self.assertIn(("output", "Building fixture index"), h_obs)
        self.assertIn(("output", "Rendered surface checked"), h_obs)

        # 2. Simulator execute() streaming with COMPNION_TRACE_DRIVE=1 in procedure
        tmp = Path(tempfile.mkdtemp(dir=support.SANDBOX, prefix="stream-exec-"))
        scripts_dir = tmp/"scripts"
        scripts_dir.mkdir()
        (scripts_dir/"ready-drivers.sh").write_text("#!/bin/bash\necho 'Building UI driver…'\necho 'Starting phone driver (PhoneDriver)…'\n")
        (scripts_dir/"ready-drivers.sh").chmod(0o755)
        (scripts_dir/"shot.sh").write_text(
            f"#!{sys.executable}\nimport base64, pathlib, sys\n"
            "png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+pZ1kAAAAASUVORK5CYII=')\n"
            "pathlib.Path(sys.argv[2]).write_bytes(png)\n"
        )
        (scripts_dir/"shot.sh").chmod(0o755)
        (scripts_dir/"drive.sh").write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, subprocess, sys\n"
            "side, raw = sys.argv[1], sys.argv[2]\n"
            "if raw == '-': raw = sys.stdin.read()\n"
            "if os.environ.get('COMPANION_TRACE_DRIVE') == '1' and os.environ.get('RUN_DIR'):\n"
            f"    subprocess.run([sys.executable, {str(support.ROOT/'engine'/'timeline.py')!r}, '--drive', os.environ['RUN_DIR'], os.environ.get('COMPANION_TRACE_CASE', ''), os.environ.get('COMPANION_TRACE_STEP', ''), side], input=raw, text=True, check=True)\n"
            "cmd = json.loads(raw)\n"
            "if cmd.get('action') == 'tree':\n"
            f"    tf = pathlib.Path({str(tmp/'t.txt')!r})\n"
            "    tf.write_text('Element subtree:\\n  Window (Main), 0x01, {{0.0, 0.0}, {400.0, 800.0}}\\n    Button, 0x02, {{20.0, 40.0}, {120.0, 24.0}}, label: \\'Welcome\\'')\n"
            "    print(json.dumps({'ok': True, 'message': 'tree written', 'file': str(tf)}))\n"
            "elif cmd.get('action') == 'exists':\n"
            "    print(json.dumps({'ok': True, 'message': 'true'}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'message': 'ok'}))\n"
        )
        (scripts_dir/"drive.sh").chmod(0o755)

        plan = {
            "title": "Streaming suite",
            "targets": {"phone": "com.example.app"},
            "cases": {
                "S1": {
                    "group": "G", "title": "Streamed case", "precondition": "Ready",
                    "action": "Run procedure and check", "expected": "Visible",
                    "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [
                        {
                            "id": "prep", "setup": True, "readiness": {"routes": []},
                            "action": "Check Welcome", "expected": "Welcome visible",
                            "checks": [{"on": "phone", "screen": "WelcomeScreen", "within": 1,
                                        "layouts": [[{"role": "Button", "label": "Welcome"}]]}],
                        },
                        {
                            "id": "act", "procedure": "do-work",
                            "action": "Run pack procedure", "expected": "Done",
                            "checks": [{"on": "phone", "exists": True, "label": "Welcome", "within": 1}],
                        },
                    ],
                },
            },
        }
        flow_runner.apply_pack_navigation(plan, None)
        ws, _, _ = support.workspace(plan)
        ws.config["simulators"] = {"phone": "PHONE-1"}
        ws.config["autoPrepare"] = False
        ws.config["pack"] = str(ws.directory/"pack")
        ws.pack.mkdir()
        (ws.pack/"step.py").write_text(
            "from packkit import drive, procedure, tree\n"
            "def main():\n"
            "    print('Checking screen inside procedure', flush=True)\n"
            "    tree('phone')\n"
            "    drive('phone', 'tap', label='Welcome')\n"
            "procedure(main)\n"
        )
        ws.save()
        run_dir = ws.runs/"s-stream"
        devices_json = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-18-0": [
            {"udid": "PHONE-1", "state": "Booted", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-15"}
        ]}})
        with mock.patch.object(flow_runner, "SCRIPTS", scripts_dir), \
             mock.patch.object(flow_runner, "simctl", return_value=devices_json):
            self.assertEqual(flow_runner.execute(plan, ["S1"], run_dir, ws), 0)
        events = [json.loads(line) for line in (run_dir/"events.jsonl").read_text().splitlines()]
        obs = [(e.get("step"), e.get("phase"), e["detail"]) for e in events if e["kind"] == "observed"]
        self.assertIn(("", "driver", "Building UI driver…"), obs)
        self.assertIn(("prep", "setup", "Checking screen ‘WelcomeScreen’ (up to 1s)…"), obs)
        self.assertIn(("act", "action", "Running procedure ‘do-work’…"), obs)
        self.assertIn(("act", "output", "Checking screen inside procedure"), obs)
        self.assertIn(("act", "driver", "Phone · read accessibility tree"), obs)
        self.assertIn(("act", "driver", "Phone · tap label ‘Welcome’"), obs)
        self.assertIn(("act", "check", "Checking: Phone · label ‘Welcome’ visible (within 1s)"), obs)


if __name__ == "__main__":
    unittest.main()
