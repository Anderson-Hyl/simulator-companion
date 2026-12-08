import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import urlopen

import support
import flow_runner
import run_summary
from server import Archive, Handler, ThreadingHTTPServer


class RunSummaryUnitTests(unittest.TestCase):
    def _sample_suite(self):
        return {
            "title": "Calendar deeplinks",
            "ticket": "DEMO-42",
            "head": "0123456789abcdef0123456789abcdef01234567",
            "targets": {"phone": "com.example.calendar"},
            "cases": {
                "WEEK": {
                    "group": "Deeplinks",
                    "title": "Weekly share summary",
                    "method": "simulator",
                    "basis": "confirmed",
                    "expected": "Weekly recap shown",
                    "steps": [
                        {"id": "origin", "setup": True, "action": "Reset origin", "expected": "2020 shown"},
                        {"id": "open", "action": "Open week", "expected": "Weekly recap shown"},
                    ],
                },
                "CAL30": {
                    "group": "Deeplinks",
                    "title": "Last 30 days calendar",
                    "method": "simulator",
                    "basis": "confirmed",
                    "expected": "Calendar last 30 days shown",
                    "steps": [
                        {"id": "origin", "setup": True, "action": "Reset origin", "expected": "2020 shown"},
                        {"id": "open", "action": "Open cal30", "expected": "Calendar last 30 days shown"},
                    ],
                },
                "RETURN": {
                    "group": "Manual",
                    "title": "Back navigation",
                    "method": "manual",
                    "basis": "derived",
                    "expected": "Returns to previous screen",
                },
                "TABLET": {
                    "group": "Manual",
                    "title": "Tablet parity",
                    "method": "manual",
                    "basis": "confirmed",
                    "expected": "Matches the phone layout",
                },
            },
            "coverage": [
                {"change": "CalendarRoute.swift", "cases": ["WEEK", "CAL30", "TABLET"]},
            ],
        }

    def test_historical_mixed_pass_fail_and_manual_boundaries(self):
        run_dir = Path(tempfile.mkdtemp(dir=support.SANDBOX, prefix="rs-mixed-"))
        events = [
            {"kind": "run", "title": "Calendar deeplinks", "pid": "10", "time": "2026-11-26T14:50:35.000+08:00"},
            {"kind": "plan", "case": "WEEK", "title": "Weekly share summary", "time": "2026-11-26T14:50:35.001+08:00"},
            {"kind": "plan", "case": "CAL30", "title": "Last 30 days calendar", "time": "2026-11-26T14:50:35.002+08:00"},
            {"kind": "case", "case": "WEEK", "step": "", "time": "2026-11-26T14:50:36.000+08:00"},
            {"kind": "step", "case": "WEEK", "step": "origin", "action": "Reset origin", "expected": "2020 shown", "time": "2026-11-26T14:50:36.001+08:00"},
            {"kind": "observed", "case": "WEEK", "step": "origin", "phase": "output", "detail": "Verified historical share summary for 2020.", "time": "2026-11-26T14:50:38.000+08:00"},
            {"kind": "step", "case": "WEEK", "step": "open", "action": "Open week", "expected": "Weekly recap shown", "time": "2026-11-26T14:50:39.000+08:00"},
            {"kind": "observed", "case": "WEEK", "step": "open", "phase": "output", "detail": "WEEK: visible period and date matched (2026-11-26).", "time": "2026-11-26T14:50:41.000+08:00"},
            {"kind": "image", "case": "WEEK", "step": "open", "side": "phone", "file": "WEEK+open+phone.png", "time": "2026-11-26T14:50:42.000+08:00"},
            {"kind": "result", "case": "WEEK", "step": "open", "status": "PASS", "detail": "All declared checks matched.", "time": "2026-11-26T14:50:42.001+08:00"},
            {"kind": "case", "case": "CAL30", "step": "", "time": "2026-11-26T14:50:43.000+08:00"},
            {"kind": "step", "case": "CAL30", "step": "open", "action": "Open cal30", "expected": "Calendar last 30 days shown", "time": "2026-11-26T14:50:44.000+08:00"},
            {"kind": "image", "case": "CAL30", "step": "open", "side": "phone", "file": "CAL30+open+phone.png", "time": "2026-11-26T14:50:48.000+08:00"},
            {"kind": "result", "case": "CAL30", "step": "open", "status": "FAIL", "detail": "Rendered destination did not match expected period and date.", "time": "2026-11-26T14:50:48.001+08:00"},
            {"kind": "end", "detail": "Completed", "time": "2026-11-26T14:50:48.002+08:00"},
        ]
        (run_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
        suite = self._sample_suite()
        summary = run_summary.build_summary(
            run_summary.load_events(run_dir),
            run_name=run_dir.name,
            directory=run_dir,
            suite=suite,
            manual_reviewed={"RETURN": "reviewed"},
        )
        self.assertEqual(summary["outcome"], "FAIL")
        self.assertEqual(summary["context"]["scope"], "all")
        week_item = next(c for c in summary["cases"] if c["case"] == "WEEK")
        cal30_item = next(c for c in summary["cases"] if c["case"] == "CAL30")
        self.assertEqual(week_item["conclusion"], "WEEK: visible period and date matched (2026-11-26).")
        self.assertEqual(week_item["conclusionSource"], "observed")
        self.assertEqual(cal30_item["status"], "FAIL")
        self.assertEqual([m["case"] for m in summary["manualCases"]], ["RETURN", "TABLET"])
        self.assertEqual(summary["coverage"][0]["cases"], [
            {"case": "WEEK", "status": "PASS"},
            {"case": "CAL30", "status": "FAIL"},
            {"case": "TABLET", "status": "MANUAL"},
        ])

        md = run_summary.render_markdown(summary)
        self.assertIn("WEEK: visible period and date matched (2026-11-26).", md)
        self.assertIn("## Needs attention", md)
        self.assertIn("CAL30+open+phone.png", md)
        self.assertIn("## Coverage boundaries", md)
        self.assertIn("`RETURN`", md)

    def test_partial_single_case_run_and_shared_blocker_grouping(self):
        suite = self._sample_suite()
        suite["cases"]["MONTH"] = dict(suite["cases"]["WEEK"], title="Monthly share summary")
        # Single-case run with 1 of 3 automated cases
        single_events = [
            {"kind": "run", "title": "Calendar deeplinks", "pid": "10", "time": "2026-11-26T14:14:49.000+08:00"},
            {"kind": "plan", "case": "WEEK", "title": "Weekly share summary", "time": "2026-11-26T14:14:49.001+08:00"},
            {"kind": "result", "case": "WEEK", "step": "open", "status": "PASS", "detail": "All declared checks matched.", "time": "2026-11-26T14:15:00.000+08:00"},
            {"kind": "end", "detail": "Completed", "time": "2026-11-26T14:15:00.001+08:00"},
        ]
        summary = run_summary.build_summary(single_events, run_name="single", suite=suite)
        self.assertEqual(summary["context"]["scope"], "single")
        self.assertIn("partial run", summary["headline"])
        self.assertEqual({u["case"] for u in summary["unrunAutomated"]}, {"CAL30", "MONTH"})
        # Honest boilerplate: never copy expected text ("Weekly recap shown") into PASS conclusion.
        self.assertNotIn("Weekly recap shown", summary["cases"][0]["conclusion"])
        self.assertIn("no additional observation recorded", summary["cases"][0]["conclusion"])

        # Shared-cause blocker grouping
        blocked_events = [
            {"kind": "run", "title": "Calendar deeplinks", "pid": "11", "time": "2026-11-26T14:16:00.000+08:00"},
            {"kind": "plan", "case": "WEEK", "title": "Weekly share summary"},
            {"kind": "plan", "case": "MONTH", "title": "Monthly share summary"},
            {"kind": "result", "case": "WEEK", "step": "origin", "status": "BLOCKED", "detail": "App is on login screen."},
            {"kind": "result", "case": "MONTH", "step": "origin", "status": "BLOCKED", "detail": "App is on login screen."},
            {"kind": "end", "detail": "Completed", "time": "2026-11-26T14:16:05.000+08:00"},
        ]
        blocked_summary = run_summary.build_summary(blocked_events, run_name="blocked", suite=suite)
        self.assertEqual(len(blocked_summary["issueGroups"]), 1)
        self.assertEqual(blocked_summary["issueGroups"][0]["count"], 2)
        self.assertEqual(blocked_summary["issueGroups"][0]["cases"], ["WEEK", "MONTH"])

    def test_mixed_run_keeps_catalog_and_explains_mode_exclusions_after_an_edit(self):
        plan = json.loads(json.dumps(support.CATALOG))
        headless = dict(plan['cases']['A1'], method='headless', title='Original title')
        headless.pop('steps')
        plan['cases']['H1'] = headless
        plan['coverage'] = [{'change': 'Original feature', 'cases': ['A1', 'H1']}]
        ws, _, _ = support.workspace(plan)
        pack = ws.directory/'pack'
        pack.mkdir()
        (pack/'headless.py').write_text('raise SystemExit(3)')
        archive = Archive(ws)
        run = archive.start()
        self.assertEqual(archive.running.wait(timeout=10), 1)
        self.assertEqual((ws.runs/run/run_summary.CATALOG_SNAPSHOT).read_text(), ws.catalog.read_text())
        plan['cases']['H1']['title'] = 'New title'
        plan['coverage'] = []
        ws.catalog.write_text(json.dumps(plan))
        archive = Archive(ws)  # reopen, don't rely on a cached catalog
        archive.set_review(run, 'H1', 'passed')
        with self.assertRaises(ValueError):
            archive.set_review('', 'A1', 'passed')  # excluded, not a manual case
        snap = archive.read(run)
        self.assertEqual(snap['suite']['cases']['H1']['title'], 'Original title')
        summary = snap['summary']
        self.assertEqual(summary['context']['mode'], 'headless')
        self.assertEqual((summary['counts']['total'], summary['counts']['NOT_RUN']), (1, 0))
        self.assertEqual(summary['cases'][0]['status'], 'UNVERIFIED')
        self.assertEqual(summary['cases'][0]['reviewLabel'], 'Matches expectation')
        self.assertEqual(summary['coverage'][0]['cases'][0]['status'], 'OUT_OF_MODE')
        self.assertEqual(summary['notInRun'], summary['excludedByMode'])
        self.assertEqual(summary['excludedByMode'][0]['case'], 'A1')
        self.assertIn('Native UI', summary['excludedByMode'][0]['reason'])
        self.assertIn('Not selected in this mode', (ws.runs/run/'report.md').read_text())

    def test_legacy_without_snapshot_never_borrows_the_live_catalog(self):
        ws, _, _ = support.workspace()
        run = ws.runs/'legacy'
        run.mkdir()
        events = [{'kind': 'plan', 'case': 'A1', 'title': 'Old recorded title'},
                  {'kind': 'result', 'case': 'A1', 'status': 'PASS'}, {'kind': 'end', 'detail': 'Completed'}]
        (run/'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
        snap = Archive(ws).read('legacy')
        self.assertIsNone(snap['suite'])
        self.assertEqual(snap['summary']['cases'][0]['title'], 'Old recorded title')
        self.assertEqual(snap['summary']['cases'][0]['expected'], '')
        self.assertIn('No catalog snapshot', snap['summary']['context']['catalogNotice'])
        self.assertFalse(snap['report'])

    def test_packkit_finding_unproven_tree_capture_and_server_report(self):
        tmp = Path(tempfile.mkdtemp(dir=support.SANDBOX, prefix="e2e-finding-"))
        scripts_dir = tmp / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "ready-drivers.sh").write_text("#!/bin/bash\nexit 0\n")
        (scripts_dir / "ready-drivers.sh").chmod(0o755)
        (scripts_dir / "shot.sh").write_text(
            f"#!{sys.executable}\nimport base64, pathlib, sys\n"
            "png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+pZ1kAAAAASUVORK5CYII=')\n"
            "pathlib.Path(sys.argv[2]).write_bytes(png)\n"
        )
        (scripts_dir / "shot.sh").chmod(0o755)
        (scripts_dir / "drive.sh").write_text(
            f"#!{sys.executable}\nimport json, pathlib, sys\n"
            "cmd = json.load(sys.stdin) if sys.argv[2] == '-' else json.loads(sys.argv[2])\n"
            "if cmd.get('action') == 'tree':\n"
            f"    tf = pathlib.Path({str(tmp / 'tree.txt')!r})\n"
            "    tf.write_text('Element subtree:\\n  Window, 0x01, {{0, 0}, {400, 800}}\\n    StaticText, 0x02, {{10, 10}, {100, 20}}, label: \\'Calendar\\'')\n"
            "    print(json.dumps({'ok': True, 'message': 'tree written', 'file': str(tf)}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True, 'message': 'ok'}))\n"
        )
        (scripts_dir / "drive.sh").chmod(0o755)

        plan = {
            "title": "Findings suite",
            "head": "1234567890abcdef",
            "targets": {"phone": "com.example.app"},
            "cases": {
                "P1": {
                    "group": "G", "title": "Structured pass", "precondition": "Ready",
                    "action": "Verify", "expected": "Shown", "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [{"id": "s1", "procedure": "do-pass", "action": "Check", "expected": "Shown"}],
                },
                "U1": {
                    "group": "G", "title": "Inconclusive check", "precondition": "Ready",
                    "action": "Verify", "expected": "Range shown", "source": "Spec", "basis": "confirmed", "method": "simulator",
                    "steps": [{"id": "s1", "procedure": "do-unproven", "action": "Check", "expected": "Range shown"}],
                },
            },
        }
        workspace, _, _ = support.workspace(plan)
        workspace.config["simulators"] = {"phone": "PHONE-1"}
        workspace.config["autoPrepare"] = False
        workspace.config["pack"] = str(workspace.directory / "pack")
        workspace.pack.mkdir()
        (workspace.pack / "step.py").write_text(
            "import sys\n"
            "from packkit import Unproven, finding, procedure\n"
            "def main():\n"
            "    proc = sys.argv[1]\n"
            "    if proc == 'do-pass':\n"
            "        finding('pass', 'Calendar tab active with 30 D selected', behavior='Calendar deeplink', expected='30 D selected')\n"
            "    else:\n"
            "        finding('unverified', 'Title visible, date range unreadable from AX tree', behavior='Date range check')\n"
            "        raise Unproven('Need visual check of date range.')\n"
            "procedure(main)\n"
        )
        workspace.save()

        run_dir = workspace.runs / "run-finding"
        devices_json = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-18-4": [
            {"udid": "PHONE-1", "state": "Booted", "name": "iPhone 13 mini", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-13-mini"}
        ]}})
        with mock.patch.object(flow_runner, "SCRIPTS", scripts_dir), \
             mock.patch.object(flow_runner, "simctl", return_value=devices_json):
            code = flow_runner.execute(plan, ["P1", "U1"], run_dir, workspace)
        self.assertEqual(code, 0)  # PASS + UNVERIFIED -> exit 0
        self.assertTrue((run_dir / "U1+s1+phone.tree.txt").is_file())

        self.assertEqual(json.loads((run_dir / run_summary.CATALOG_SNAPSHOT).read_text()), plan)
        archive = Archive(workspace)
        archive.set_review("run-finding", "P1", "passed")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.archive = archive
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(base + "/api/runs/run-finding") as resp:
                snapshot = json.loads(resp.read())
            summary = snapshot["summary"]
            self.assertEqual(summary["context"]["targets"]["phone"]["device"], "iPhone 13 mini (iOS 18.4)")
            p1 = next(c for c in summary["cases"] if c["case"] == "P1")
            u1 = next(c for c in summary["cases"] if c["case"] == "U1")
            self.assertEqual(p1["conclusion"], "Calendar deeplink: Calendar tab active with 30 D selected")
            self.assertEqual(u1["status"], "UNVERIFIED")
            self.assertTrue(any(ev["file"] == "U1+s1+phone.tree.txt" for ev in u1["evidenceFiles"]))

            with urlopen(base + "/evidence/run-finding/report.md") as resp:
                original = resp.read()
            self.assertEqual(original, (run_dir / 'report.md').read_bytes())
            self.assertNotIn(b'## Human review', original)
            with urlopen(base + "/evidence/run-finding/reviewed-report.md") as resp:
                md = resp.read().decode("utf-8")
            self.assertIn('**Run:** `run-finding`', md)
            self.assertRegex(md, r'Reviewed report · Exported \d{4}-\d{2}-\d{2}T')
            self.assertIn("Calendar deeplink: Calendar tab active with 30 D selected", md)
            self.assertIn("U1+s1+phone.tree.txt", md)
            self.assertIn("P1 · Done · Matches expectation", md)
            self.assertEqual(md.count("## Human review"), 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
