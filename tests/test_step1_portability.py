"""Step 1 portability tests: external sandbox isolation, multi-agent install/hooks, and multi-platform targets."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import support
import agents
import flow_runner
import handoff
import sandbox
import simulator_lock
import targets as target_specs
from server import Archive
from test_side_chat import ask
import side_chat


def _tree_digest(root):
    """Snapshot every relative path, type, and SHA-256 under `root` to verify zero mutation."""
    snapshot = {}
    for item in sorted(root.rglob("*")):
        rel = str(item.relative_to(root))
        if item.is_symlink():
            snapshot[rel] = f"link:{os.readlink(item)}"
        elif item.is_dir():
            snapshot[rel] = "dir"
        elif item.is_file():
            snapshot[rel] = hashlib.sha256(item.read_bytes()).hexdigest()
    return snapshot


def _run_cli(*args):
    return subprocess.run([sys.executable, str(support.ROOT/"bin"/"companion"), *args],
                          capture_output=True, text=True)


class Step1PortabilityTests(unittest.TestCase):
    def test_agy_print_flag_consumes_the_prompt_not_a_permission_flag(self):
        argv = agents.command_for('agy')
        self.assertEqual(argv[argv.index('-p') + 1], '{prompt}')

    def test_sandbox_keeps_host_repo_and_git_dir_untouched(self):
        repo = support.repository()
        (repo/"WIP.txt").write_text("developer wip\n")
        ws, _, _ = support.workspace(project=repo)
        before_snapshot = _tree_digest(repo)

        created = _run_cli("sandbox", ws.name, "create")
        self.assertEqual(created.returncode, 0, created.stderr)
        info = json.loads(created.stdout)
        box_project = Path(info["sandbox_project"])
        self.assertTrue((box_project/"WIP.txt").is_file())
        self.assertEqual((box_project/"WIP.txt").read_text(), "developer wip\n")

        # Modify a tracked file, stage one, and create an untracked file inside the sandbox.
        (box_project/"README.md").write_text("project\n// test-only log\n")
        (box_project/"E2EHelper.swift").write_text("let enabled = true\n")
        support.git(box_project, "add", "E2EHelper.swift")

        diff_res = _run_cli("sandbox", ws.name, "diff")
        self.assertEqual(diff_res.returncode, 0, diff_res.stderr)
        self.assertIn("// test-only log", diff_res.stdout)
        self.assertIn("E2EHelper.swift", diff_res.stdout)

        saved = _run_cli("sandbox", ws.name, "save-patch", "logging.patch")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        patch_path = Path(saved.stdout.strip())
        self.assertEqual(patch_path.parent, ws.directory/"patches")
        self.assertTrue(patch_path.is_file())

        reset_res = _run_cli("sandbox", ws.name, "reset")
        self.assertEqual(reset_res.returncode, 0, reset_res.stderr)
        self.assertEqual((box_project/"README.md").read_text(), "project\n")
        self.assertFalse((box_project/"E2EHelper.swift").exists())
        self.assertEqual(_run_cli("sandbox", ws.name, "diff").stdout, "")

        apply_res = _run_cli("sandbox", ws.name, "apply", str(patch_path))
        self.assertEqual(apply_res.returncode, 0, apply_res.stderr)
        self.assertIn("// test-only log", (box_project/"README.md").read_text())
        self.assertTrue((box_project/"E2EHelper.swift").is_file())

        clean_res = _run_cli("sandbox", ws.name, "clean")
        self.assertEqual(clean_res.returncode, 0, clean_res.stderr)
        self.assertFalse(sandbox.root_for(ws).exists())

        # Host repository and its entire .git directory must remain byte-for-byte identical.
        self.assertFalse((repo/".git"/"worktrees").exists())
        self.assertEqual(_tree_digest(repo), before_snapshot)

    def test_sandbox_detaches_from_git_worktree_and_monorepo_subdir(self):
        main_repo = support.repository()
        (main_repo/"packages"/"ios").mkdir(parents=True)
        (main_repo/"packages"/"ios"/"App.swift").write_text("struct App {}\n")
        support.git(main_repo, "add", "-A")
        support.git(main_repo, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "add ios pkg")

        wt_dir = Path(tempfile.mkdtemp(dir=support.SANDBOX, prefix="wt-"))/"checkout"
        support.git(main_repo, "worktree", "add", "-q", str(wt_dir), "-b", "feature/test")
        subproject = wt_dir/"packages"/"ios"
        wt_before = _tree_digest(wt_dir)
        main_git_before = _tree_digest(main_repo/".git")

        new_res = _run_cli("new", "mono-ws", "--project", str(subproject), "--mac-bundle", "com.example.mac")
        self.assertEqual(new_res.returncode, 0, new_res.stderr)
        ws_dir = Path(new_res.stdout.strip())
        catalog = json.loads((ws_dir/"catalog.json").read_text())
        self.assertEqual(catalog["targets"], {"mac": "com.example.mac"})

        # Add a minimal case so doctor's catalog check validates cleanly.
        catalog["cases"] = {
            "M1": {
                "group": "Desktop", "title": "Launch", "precondition": "Installed.", "action": "Open.",
                "expected": "Window shows.", "source": "Spec", "basis": "confirmed", "method": "simulator",
                "steps": [{"id": "open", "action": "Check", "expected": "Visible",
                           "checks": [{"on": "mac", "exists": True, "label": "Main"}]}],
            }
        }
        (ws_dir/"catalog.json").write_text(json.dumps(catalog))

        doctor = _run_cli("doctor", "mono-ws")
        self.assertIn(f"repository {subproject.resolve()} (git root: {wt_dir.resolve()})", doctor.stdout)
        self.assertNotIn("Not a git repository", doctor.stdout)

        sbx = json.loads(_run_cli("sandbox", "mono-ws", "create").stdout)
        self.assertTrue(Path(sbx["sandbox_project"]).joinpath("App.swift").is_file())
        self.assertEqual(Path(sbx["sandbox_project"]).relative_to(Path(sbx["source_root"])), Path("packages/ios"))
        Path(sbx["sandbox_project"], "App.swift").write_text("struct App { let patched = true }\n")
        self.assertIn("patched = true", _run_cli("sandbox", "mono-ws", "diff").stdout)

        self.assertEqual(_tree_digest(wt_dir), wt_before)
        self.assertEqual(_tree_digest(main_repo/".git"), main_git_before)

    def test_operate_subprocess_cannot_write_tracked_untracked_or_ignored_paths(self):
        repo = support.repository()
        (repo/".gitignore").write_text("*.log\n")
        support.git(repo, "add", ".gitignore")
        support.git(repo, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "gitignore")
        # Developer has pre-existing uncommitted WIP before side chat runs.
        (repo/"README.md").write_text("project\nuser wip line\n")

        ws, session, _ = support.workspace(project=repo)
        chat = side_chat.SideChat(ws.directory)
        protected = [repo/"README.md", repo/"rogue.txt", repo/"debug.log", repo/".git"/"companion-test"]
        for path in protected:
            with self.subTest(path=path.name):
                record = ask(chat, {"write": [str(path)]})
                self.assertEqual(record["state"], "failed")
                self.assertIn("PermissionError", record["text"])
        self.assertEqual((repo/"README.md").read_text(), "project\nuser wip line\n")
        self.assertFalse(any(path.exists() for path in protected[1:]))
        self.assertFalse(any(i["kind"] == "repository-changed" for i in handoff.items(session)))

    def test_multi_agent_install_uninstall_and_antigravity_hook_protocol(self):
        fake_home = Path(tempfile.mkdtemp(dir=support.SANDBOX, prefix="home-"))
        agy_hooks = fake_home/".gemini"/"config"/"hooks.json"
        agy_hooks.parent.mkdir(parents=True)
        agy_hooks.write_text(json.dumps({"_otty": {"PreInvocation": [{"type": "command", "command": "echo otty"}]}}))
        claude_settings = fake_home/".claude"/"settings.json"
        claude_settings.parent.mkdir(parents=True)
        claude_settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"_otty": True, "hooks": [{"type": "command", "command": "echo otty"}]}]}}))

        env = dict(os.environ, HOME=str(fake_home))
        res = subprocess.run([str(support.ROOT/"install.sh"), "--agents", "agy,claude,codex,kiro"],
                             env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

        for rel in (
            ".local/bin/companion",
            ".gemini/config/skills/simulator-companion",
            ".claude/skills/simulator-companion",
            ".codex/skills/simulator-companion",
            ".kiro/skills/simulator-companion",
        ):
            self.assertTrue((fake_home/rel).is_symlink(), f"missing symlink {rel}")

        agy_data = json.loads(agy_hooks.read_text())
        self.assertIn("_otty", agy_data)
        self.assertIn("simulator-companion-handoff", agy_data)
        claude_data = json.loads(claude_settings.read_text())
        self.assertEqual(len(claude_data["hooks"]["UserPromptSubmit"]), 2)
        self.assertTrue((fake_home/".kiro"/"hooks"/"simulator-companion-handoff.json").is_file())

        # Test Antigravity PreInvocation JSON contract and `pull` for hookless agents like Codex.
        handoff.open_outbox("conv_agy_1")
        idle_out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps({"conversationId": "conv_agy_1", "hookEventName": "PreInvocation"}))), \
                mock.patch("sys.stdout", idle_out):
            self.assertEqual(handoff.deliver(), 0)
        self.assertEqual(json.loads(idle_out.getvalue()), {})

        item_id = handoff.add("conv_agy_1", "finding", "Button clipped", "Details")
        busy_out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps({"conversationId": "conv_agy_1", "hookEventName": "PreInvocation"}))), \
                mock.patch("sys.stdout", busy_out):
            self.assertEqual(handoff.deliver(), 0)
        payload = json.loads(busy_out.getvalue())
        self.assertIn(item_id, payload["injectSteps"][0]["systemMessage"]["systemMessage"])

        codex_item = handoff.add("sess_codex", "question", "Need token?", "Provide test login.")
        pulled = _run_cli("outbox", "--session", "sess_codex", "pull")
        self.assertEqual(pulled.returncode, 0, pulled.stderr)
        self.assertIn(codex_item, pulled.stdout)
        self.assertEqual(_run_cli("outbox", "--session", "sess_codex", "pull").stdout, "")

        # Uninstall cleans our hooks & links while preserving existing user hooks.
        unres = subprocess.run([str(support.ROOT/"uninstall.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(unres.returncode, 0, unres.stderr)
        self.assertFalse((fake_home/".local/bin/companion").exists())
        self.assertFalse((fake_home/".kiro"/"hooks"/"simulator-companion-handoff.json").exists())
        self.assertEqual(list(json.loads(agy_hooks.read_text()).keys()), ["_otty"])
        self.assertEqual(len(json.loads(claude_settings.read_text())["hooks"]["UserPromptSubmit"]), 1)

    def test_targets_support_ipad_ios_and_macos_with_independent_locks(self):
        devices_payload = {
            "devices": {
                "com.apple.CoreSimulator.SimRuntime.iOS-18-4": [
                    {"udid": "PHONE-1", "state": "Booted", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-16"},
                    {"udid": "IPAD-1", "state": "Booted", "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPad-Pro-11-inch-M4"},
                ]
            }
        }
        with mock.patch.object(flow_runner, "simctl", return_value=json.dumps(devices_payload)) as simctl_mock:
            self.assertEqual(flow_runner.devices({"ipad": "com.example.ipad"}), {"ipad": "IPAD-1"})
            self.assertEqual(flow_runner.devices({"ios": "com.example.uni"}, configured={"ios": "IPAD-1"}), {"ios": "IPAD-1"})
            simctl_mock.reset_mock()
            self.assertEqual(flow_runner.devices({"mac": "com.example.mac"}), {"mac": "host"})
            simctl_mock.assert_not_called()

        specs = target_specs.parse_targets({"desktop": {"platform": "macos", "bundleId": "com.example.mac"}})
        self.assertEqual(specs["desktop"].driver_scheme, "MacDriver")
        self.assertFalse(specs["desktop"].uses_simulator)

        # Holding macos-ui lock must not mark an unrelated PHONE-1 workspace busy.
        ws_phone, _, _ = support.workspace(catalog={
            "title": "Phone only",
            "targets": {"phone": "com.example.app"},
            "cases": support.CATALOG["cases"],
        })
        ws_phone.config["simulators"] = {"phone": "PHONE-1"}
        ws_phone.save()
        archive_phone = Archive(ws_phone)
        try:
            self.assertTrue(simulator_lock.acquire(["macos-ui"], pid=os.getpid()))
            self.assertFalse(archive_phone.is_busy())
        finally:
            simulator_lock.release(["macos-ui"], pid=os.getpid())


if __name__ == "__main__":
    unittest.main()
