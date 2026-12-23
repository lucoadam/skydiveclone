"""Auto approval is scoped to input and never grants desktop access by itself."""

import io
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, call, patch

import skydive
from config import Settings
from executor import Executor
from safety import AbortController, AbortedError, DeclinedError, SafetyBlockedError, SafetyGate


class AutoModeTests(unittest.TestCase):
    def test_cli_and_settings(self):
        for argv in (["--mode", "auto"], ["--auto-approve"], ["--background", "--auto-approve"]):
            settings = Settings()
            skydive.apply_cli(settings, skydive.parse_args(argv))
            self.assertEqual(settings.mode, "auto")
            self.assertFalse(settings.auto_approve)  # --yes is a separate override
        with patch.dict(os.environ, {"SKYDIVE_MODE": "auto"}, clear=True):
            settings = Settings.from_env()
            self.assertEqual(settings.mode, "auto")
            skydive.apply_cli(settings, skydive.parse_args(["--mode", "review"]))
            self.assertEqual(settings.mode, "review")
        self.assertEqual(Settings().mode, "review")

    def test_actions_skip_prompts_but_provider_still_asks(self):
        approve = Mock(return_value=False)
        gate = SafetyGate(mode="auto", approver=approve)
        inp = Mock(background=False)
        executor = Executor(inp, gate)
        executor.perform({"type": "click", "x": 10, "y": 20})
        executor.perform({"type": "type", "text": "delete"}, direct=True)
        executor.perform({"type": "keypress", "keys": ["CMD", "Q"]})
        approve.assert_not_called()
        inp.click.assert_called_once()
        inp.type_text.assert_called_once_with("delete")
        inp.keypress.assert_called_once_with(["CMD", "Q"])
        with redirect_stdout(io.StringIO()), self.assertRaises(DeclinedError):
            gate.approve_safety_checks([{"code": "warning", "message": "Verify this screen"}])
        approve.assert_called_once()

    def test_stop_and_restricted_apps_still_block(self):
        inp = Mock(background=False)
        abort = AbortController()
        gate = SafetyGate(mode="auto", app_guard=lambda: ("Terminal", "com.apple.Terminal"))
        executor = Executor(inp, gate, abort_check=abort.check)
        with self.assertRaises(SafetyBlockedError):
            executor.perform({"type": "keypress", "keys": ["TAB"]})
        gate.app_guard = None
        abort.abort("Stop button")
        with self.assertRaises(AbortedError):
            executor.perform({"type": "keypress", "keys": ["TAB"]})
        self.assertFalse(inp.method_calls)

    def test_guide_session_cannot_be_switched_to_input(self):
        settings = Settings(mode="guide")
        gate = SafetyGate(mode="guide")
        with redirect_stdout(io.StringIO()):
            self.assertTrue(skydive.handle_mode_command("/mode auto", settings, gate, Mock()))
        self.assertEqual(settings.mode, "guide")
        self.assertEqual(gate.mode, "guide")

    def test_command_bar_auto_guide_and_review_in_one_session(self):
        settings = Settings(bar=True)
        bar = Mock(enabled=True)
        bar.next_event.side_effect = [
            {"event": "submit", "text": command} for command in (
                "/mode auto", "press tab", "guide: press escape", "press return",
                "/mode review", "press space", "/quit",
            )
        ]
        bar.next_event_timeout.side_effect = [{"event": "next"}, {"event": "approval", "approved": False}]
        with patch("skydive.Settings.from_env", return_value=settings), patch(
            "safety.AbortController.start"
        ), patch("safety.AbortController.wait"), patch(
            "mac_apps.foreground_identity", return_value=("Editor", "test.editor")
        ), patch("bar.CommandBar", return_value=bar), patch(
            "overlay.Overlay", return_value=Mock(visible=False)
        ), patch("input_mac.MacInput") as inp, patch(
            "screen.ScreenCapture"
        ) as capture, patch("input_mac.current_position", return_value=(1, 2)), redirect_stdout(io.StringIO()):
            capture.return_value.point_width = 800
            capture.return_value.point_height = 600
            self.assertEqual(skydive.main([]), 0)
        self.assertEqual(inp.return_value.method_calls, [call.keypress(["TAB"]), call.keypress(["RETURN"])])
        self.assertEqual(bar.next_event_timeout.call_count, 2)
        self.assertEqual(settings.mode, "review")
        self.assertFalse(bar.auto_approve)
