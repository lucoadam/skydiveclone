"""Local desktop overlay and interactive guide behavior. No live input or API calls."""

import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import skydive
from config import Settings, build_instructions
from direct import try_direct
from displays import Display, Layout
from executor import Executor
from labels import Target
from overlay import note_origin
from safety import AbortController, AbortedError, DeclinedError, SafetyGate
from ui_state import Control, Observer, after_action


class GuidanceTests(unittest.TestCase):
    def test_defaults_and_opt_out(self):
        for argv, expected in [
            ([], True), (["--no-hud"], False), (["--background"], False),
            (["--background-app", "Notes"], False), (["--background", "--hud"], True),
        ]:
            config = Settings()
            skydive.apply_cli(config, skydive.parse_args(argv))
            self.assertEqual(config.show_hud, expected, argv)
        with patch.dict(os.environ, {"SKYDIVE_HUD": "false"}, clear=True):
            config = Settings.from_env()
            self.assertFalse(config.show_hud)
            skydive.apply_cli(config, skydive.parse_args(["--hud"]))
            self.assertTrue(config.show_hud)

    def test_prior_control_and_retina_click_before_review(self):
        screens = [Display(1, 0, 0, 800, 600), Display(2, -700, -100, 700, 500)]
        with patch("displays.connected", return_value=screens):
            layout = Layout("all")
            source = Mock(layout=layout)
            obs = Observer(source, "ui", None, None)
            obs.previous = {Control("Row", "", (0, 0, 200, 100)),
                            Control("Button", "Save", (10, 20, 80, 30))}
            hud = Mock(automatic=True)
            inp = Mock(background=False)

            def decline(_):
                hud.cursor.assert_called_once_with(-650, -65)
                hud.highlight.assert_called_once_with(-694, -84, 88, 38)
                self.assertIn("Save", hud.note.call_args.args[0])
                return False

            gate = SafetyGate(mode="review", approver=decline)
            ex = Executor(inp, gate, layout=layout, overlay=hud, control_at=obs.control_at,
                          coord_scale=(2, 2))
            with self.assertRaises(DeclinedError), redirect_stdout(io.StringIO()):
                ex.perform({"type": "click", "x": 100, "y": 70})
            self.assertFalse(inp.method_calls)
            self.assertFalse(source.method_calls)

    def test_direct_mark_and_note_stay_on_label_without_opt_in(self):
        hud = Mock(automatic=False)
        inp = Mock(background=False)
        ex = Executor(inp, SafetyGate(mode="review"), overlay=hud)
        capture = Mock(background=False, point_width=500, point_height=300, observe_mode="ui")
        capture.targets.return_value = [Target(1, "Save", 100, 20, 80, 30)]
        outcome = try_direct('draw a circle around Save then highlight Save then note "Start here"',
                             capture=capture, executor=ex, overlay=hud)
        self.assertTrue(outcome.has_markers)
        self.assertEqual([c.args[0] for c in hud.marker.call_args_list], ["circle", "box"])
        hud.note.assert_called_once_with("Start here", 140, 35)
        capture.grab.assert_not_called()
        self.assertFalse(inp.method_calls)
        ex.safety.auto_approve = True
        ex.perform({"type": "click", "x": 5, "y": 10})
        hud.cursor.assert_not_called()
        self.assertEqual(hud.note.call_count, 1)

    def test_cue_does_not_echo_text_or_url(self):
        hud = Mock(automatic=True)
        ex = Executor(Mock(background=False), SafetyGate(auto_approve=True), overlay=hud)
        ex.perform({"type": "click", "x": 1, "y": 2})
        ex.perform({"type": "type", "text": "private message"})
        ex.perform({"type": "open_url", "text": "https://example.com/private"})
        self.assertNotIn("private", str(hud.method_calls))
        self.assertIn("Step 3", hud.note.call_args.args[0])

    def test_note_above_target_near_lower_edge_of_secondary_display(self):
        left, top = note_origin(590, 490, 200, 44, (0, 120, 600, 380),
                                {"y": 465, "height": 34})
        self.assertLessEqual(left + 200, 592)
        self.assertLessEqual(top + 44, 455)
        self.assertGreaterEqual(top, 128)

    def test_guide_stops_before_next_step_even_with_yes(self):
        hud = Mock()
        inp = Mock(background=False)
        abort = AbortController(False)
        bar = Mock()
        bar.next_event_timeout.side_effect = [None, {"event": "stop"}]
        ex = Executor(inp, SafetyGate(mode="guide", auto_approve=True), overlay=hud,
                      guide_step=lambda text: skydive.wait_for_step(bar, abort, text))
        capture = SimpleNamespace(background=False, point_width=500, point_height=300)
        with self.assertRaises(AbortedError), redirect_stdout(io.StringIO()):
            try_direct("scroll down then press return", capture=capture, executor=ex, overlay=hud)
        self.assertFalse(inp.method_calls)
        self.assertEqual(bar.status.call_count, 1)
        self.assertEqual(bar.status.call_args.args[0], "guide")
        self.assertEqual(hud.marker.call_args.args[0], "circle")

    def test_prefixed_walkthrough_then_normal_task_in_same_bar(self):
        config = Settings(bar=True, observe="ui")
        bar = Mock(enabled=True)
        bar.next_event.side_effect = [
            {"event": "submit", "text": "Walk me through click Save then press return"},
            {"event": "submit", "text": "press tab"},
            {"event": "quit"},
        ]
        hud = Mock(visible=False)
        controls = [Control("Button", "Save", (20, 40, 60, 20))]
        events = iter(["next", "next", "approval"])

        def reply(_timeout):
            kind = next(events)
            self.assertEqual(bar.set_abort.call_args.args[0].mouse_takeover, kind == "approval")
            self.assertEqual(config.mode, "review" if kind == "approval" else "guide")
            return {"event": kind, "approved": True}

        bar.next_event_timeout.side_effect = reply
        with patch("skydive.Settings.from_env", return_value=config), patch(
            "safety.AbortController.start"
        ), patch("safety.AbortController.wait"), patch(
            "mac_apps.foreground_identity", return_value=("Editor", "test.editor")
        ), patch("bar.CommandBar", return_value=bar), patch(
            "overlay.Overlay", return_value=hud
        ), patch("input_mac.MacInput") as mac, patch(
            "screen.ScreenCapture"
        ) as capture, patch("ui_state._native", return_value=controls), patch(
            "input_mac.current_position", return_value=(10, 20)
        ), redirect_stdout(io.StringIO()):
            screen = capture.return_value
            del screen.page
            screen.layout.x = screen.layout.y = 0
            screen.layout.global_point.side_effect = lambda x, y: (x, y)
            screen.point_width, screen.point_height = 600, 450
            self.assertEqual(skydive.main([]), 0)
        self.assertEqual(mac.return_value.method_calls, [call.keypress(["TAB"])])
        hud.highlight.assert_called_once_with(16, 36, 68, 28)
        guide_notes = [c.args[1] for c in bar.status.call_args_list if c.args[0] == "guide"]
        self.assertEqual(len(guide_notes), 2)
        self.assertIn("Save", guide_notes[0])
        self.assertIn("Step 2", guide_notes[1])
        self.assertEqual(config.mode, "review")
        screen.grab.assert_not_called()

    def test_capture_order_and_guide_prompt(self):
        work = Mock()
        settings = Settings(mode="guide", settle_seconds=0.2)
        after_action(work.source, settings, work.abort, work.hud, "points")
        calls = work.method_calls
        self.assertLess(calls.index(call.abort.wait(0.2)), calls.index(call.hud.hide()))
        self.assertLess(calls.index(call.hud.hide()), calls.index(call.source.screenshot("points")))
        work.hud.show.assert_not_called()
        prompt = build_instructions(settings, SimpleNamespace(point_width=600, point_height=400), "points")
        self.assertIn("one input action", prompt)
        self.assertNotIn("Batch predictable", prompt)
