import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import support
import covering_resolver
import flow_runner
import packkit


def frame(left, top, width, height):
    return f"{{{{{left}, {top}}}, {{{width}, {height}}}}}"


def node(role, label=None, identifier=None, index=1, x=0, y=0, w=100, h=40, depth=1):
    parts = [f"{'    ' * depth}{role}, 0x{index:02x}, {frame(x, y, w, h)}"]
    if label is not None:
        parts.append(f"label: '{label}'")
    if identifier is not None:
        parts.append(f"identifier: '{identifier}'")
    return ", ".join(parts)


def window(nodes, index=1, left=0, top=0, width=375, height=812):
    return "\n".join([f"  Window, 0x{index:02x}, {frame(left, top, width, height)}", *nodes])


def snapshot(*windows):
    return "Attributes: Application, 0x1000, pid: 1, label: 'App'\nElement subtree:\n" + "\n".join(windows)


def alert(message, *buttons, index=2):
    lines = [node("Alert", message, index=index, x=52, y=340, w=270, h=148, depth=1)]
    lines.append(node("StaticText", message, index=index + 1, x=68, y=360, w=238, h=44, depth=2))
    for offset, button in enumerate(buttons):
        lines.append(node("Button", button, index=index + 2 + offset, x=52, y=410 + 44 * offset, w=270, h=44, depth=2))
    return lines


def tip(message="A one-time tip", button="Close"):
    return snapshot(window(alert(message, button)))


class CoverShapeTests(unittest.TestCase):
    def setUp(self):
        covering_resolver._store_path().unlink(missing_ok=True)

    def test_acknowledgment_can_confirm_an_unrecognized_action(self):
        for label in ("OK", "Okay", "확인", "了解"):
            with self.subTest(label=label):
                tree = snapshot(window(alert("Send this message now?", label)))
                self.assertEqual(covering_resolver.decide(tree).action, "refuse")

    def test_previous_acknowledgment_lesson_does_not_override_refusal(self):
        tree = snapshot(window(alert("Send this message now?", "OK")))
        signature = covering_resolver.cover(tree).signature
        key = f"com.example|ios|{signature}"
        covering_resolver.record(key, "com.example", "ios", "alert", {"role": "Button", "label": "OK"}, "old rule")
        self.assertIsNotNone(covering_resolver.lookup(key))
        self.assertEqual(covering_resolver.decide(tree, bundle="com.example", platform="ios").action, "refuse")
        self.assertIsNone(covering_resolver.lookup(key))

    def test_close_identifier_does_not_override_an_acknowledgment_label(self):
        tree = snapshot(window([
            node("Sheet", "Publish?", index=2, x=10, y=100, w=300, h=300),
            node("Button", "OK", identifier="CloseButton", index=3, x=20, y=200, w=100, h=44, depth=2),
        ]))
        self.assertEqual(covering_resolver.decide(tree).action, "refuse")

    def test_watch_onboarding_tip_without_an_overlay_role_is_still_a_cover(self):
        tree = snapshot(
            window([
                node("NavigationBar", identifier="_TtGC7SwiftUI29PresentationHosting", index=2, x=0, y=0, w=208, h=62),
                node("Button", identifier="BackButton", index=3, x=15, y=18, w=35, h=35, depth=2),
                node("Image", identifier="new_workout_view", index=4, x=36, y=62, w=136, h=124),
                node("StaticText", "新锻炼视图已上线！", index=5, x=38, y=194, w=131, h=20),
                node("Button", "确定", index=6, x=15, y=222, w=178, h=52),
            ], index=1, width=208, height=248),
            window([], index=2, left=200, top=45, width=6, height=46),
        )
        decision = covering_resolver.decide(tree, bundle="com.example", platform="watchos")
        self.assertEqual((decision.action, decision.control), ("tap", {"role": "Button", "identifier": "BackButton"}))

    def test_destructive_confirmation_chooses_cancel_not_discard(self):
        tree = snapshot(window(alert("Discard workout?", "Discard", "Cancel")))
        decision = covering_resolver.decide(tree, bundle="com.example", platform="ios")
        self.assertEqual(decision.action, "tap")
        self.assertEqual(decision.control["label"], "Cancel")

    def test_permission_prompt_is_refused(self):
        tree = snapshot(window(alert("Allow access to your location?", "Allow Once", "Don't Allow")))
        decision = covering_resolver.decide(tree, bundle="com.example", platform="ios")
        self.assertEqual(decision.action, "refuse")
        self.assertIn("permission", decision.reason)

    def test_ambiguous_sheet_is_not_guessed(self):
        tree = snapshot(window([
            node("Sheet", "Preview", index=2, x=10, y=100, w=300, h=300),
            node("Button", "Apple", index=3, x=20, y=200, w=100, h=44, depth=2),
            node("Button", "Banana", index=4, x=150, y=200, w=100, h=44, depth=2),
        ]))
        decision = covering_resolver.decide(tree, bundle="com.example", platform="ios")
        self.assertEqual(decision.action, "refuse")

    def test_single_button_does_not_bypass_the_safety_check(self):
        for label in ("Enable", "Unknown action"):
            with self.subTest(label=label):
                self.assertEqual(covering_resolver.decide(tip(button=label)).action, "refuse")

    def test_done_on_an_ordinary_page_does_not_trigger_dismissal(self):
        tree = snapshot(window([node("Button", "Done", index=2)]))
        self.assertIsNone(covering_resolver.decide(tree))

    def test_controls_beneath_an_alert_are_never_candidates(self):
        tree = snapshot(window([
            node("Button", "Close", index=2, x=10, y=700, w=150, h=44),
            *alert("Send this message now?", "OK", index=3),
        ]))
        decision = covering_resolver.decide(tree, bundle="com.example", platform="ios")
        self.assertEqual(decision.action, "refuse")

    def test_dismissal_binds_observed_label_and_scope_even_with_an_identifier(self):
        tree = snapshot(window([
            node("Alert", "Confirm removal?", identifier="confirmation", index=2, x=10, y=100, w=300, h=300),
            node("Button", "Cancel", identifier="action", index=3, x=20, y=200, w=100, h=44, depth=2),
        ]))
        decision = covering_resolver.decide(tree)
        command = decision.dismiss_command(tree)
        self.assertEqual((command["identifier"], command["label"]), ("action", "Cancel"))
        self.assertEqual(command["coverScope"], {"role": "Alert", "identifier": "confirmation", "label": "Confirm removal?"})
        relocated = tree.replace("0x1000", "0x2000").replace("0x03", "0x0d")
        self.assertEqual(command["coverTree"], decision.dismiss_command(relocated)["coverTree"])
        replaced_control = tree.replace("label: 'Cancel'", "label: 'OK'")
        self.assertNotEqual(command["coverTree"], decision.dismiss_command(replaced_control)["coverTree"])
        self.assertEqual(covering_resolver.decide(replaced_control).action, "refuse")

    def test_a_decision_is_learned_and_reused(self):
        tree = tip()
        first = covering_resolver.decide(tree, bundle="com.example", platform="ios")
        self.assertFalse(first.learned)
        covering_resolver.remember(first, bundle="com.example", platform="ios")
        second = covering_resolver.decide(tree, bundle="com.example", platform="ios")
        self.assertTrue(second.learned)
        stored = json.loads(covering_resolver._store_path().read_text())
        self.assertIn("com.example|ios|", "\n".join(stored["covers"]))

    def test_learning_can_be_disabled(self):
        tree = tip()
        with mock.patch.dict(os.environ, {"COMPANION_LEARN_COVERS": "0"}):
            decision = covering_resolver.decide(tree, bundle="com.example", platform="ios")
            covering_resolver.remember(decision, bundle="com.example", platform="ios")
        self.assertFalse(covering_resolver._store_path().exists())


class RunnerCoverIntegrationTests(unittest.TestCase):
    def setUp(self):
        covering_resolver._store_path().unlink(missing_ok=True)

    def test_clear_coverings_uses_the_generic_resolver_when_allowed(self):
        ready = snapshot(window([node("Button", "Library", index=2, identifier="library")]))
        drive = mock.Mock()
        with mock.patch.object(flow_runner, "read_screen", side_effect=[tip(), ready]), \
             mock.patch.object(flow_runner, "sleep_interruptible"):
            flow_runner.clear_coverings("phone", [], drive, mock.Mock(), lambda text: None,
                                        allow_generic=True, context={"bundle": "com.example", "platform": "ios"})
        drive.assert_called_once()
        side, command = drive.call_args.args
        self.assertEqual((side, command["action"], command["role"], command["label"]),
                         ("phone", "dismissCover", "Button", "Close"))
        self.assertEqual(command["coverScope"], {"role": "Alert", "label": "A one-time tip"})
        self.assertRegex(command["coverTree"], r"^[0-9a-f]{64}$")

    def test_refused_presentation_without_overlay_role_blocks_setup(self):
        covered = snapshot(window([
            node("NavigationBar", identifier="PresentationHosting", index=2, x=0, y=0, w=250, h=60),
            node("Button", "OK", index=3, x=10, y=70, w=60, h=30),
        ]))
        drive = mock.Mock()
        with mock.patch.object(flow_runner, "read_screen", return_value=covered):
            with self.assertRaisesRegex(flow_runner.ObservationUnavailable, "no unambiguous dismissing control"):
                flow_runner.clear_coverings("phone", [], drive, mock.Mock(), lambda text: None, allow_generic=True)
        drive.assert_not_called()

    def test_unrecognized_overlay_still_stops_without_generic_permission(self):
        covered = snapshot(window([
            node("Popover", "Confirm", index=2, x=20, y=200, w=100, h=100),
            node("Button", "Apple", index=3, x=20, y=220, w=60, h=30, depth=2),
        ]))
        with mock.patch.object(flow_runner, "read_screen", return_value=covered), \
             mock.patch.object(flow_runner, "sleep_interruptible"):
            with self.assertRaisesRegex(flow_runner.ObservationUnavailable, "unrecognized overlay"):
                flow_runner.clear_coverings("phone", [], mock.Mock(), mock.Mock(), lambda text: None,
                                            allow_generic=False)

    def test_packkit_auto_cover_uses_raw_commands_without_recursion(self):
        ready = snapshot(window([node("Button", "Library", index=2, identifier="library")]))
        tree_file = Path(tempfile.mkdtemp(prefix="cover-tree-")) / "tree.txt"
        tree_file.write_text(tip())
        tiles = [tip(), ready]
        calls = []

        def raw(side, action, **args):
            calls.append((side, action, args))
            if action == "tree":
                tree_file.write_text(tiles.pop(0))
                return {"file": str(tree_file)}
            return {"ok": True}

        env = {"COMPANION_AUTO_COVERS": "1",
               "COMPANION_TARGETS_JSON": json.dumps({"phone": {"bundle": "com.example", "platform": "ios"}})}
        with mock.patch.dict(os.environ, env), mock.patch.object(packkit, "_raw_drive", side_effect=raw):
            packkit._clear_covers("phone")
        self.assertEqual([call[1] for call in calls], ["tree", "dismissCover", "tree"])
        self.assertEqual(calls[1][2]["label"], "Close")
        self.assertEqual(calls[1][2]["coverScope"]["role"], "Alert")


if __name__ == "__main__":
    unittest.main()
