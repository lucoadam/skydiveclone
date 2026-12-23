"""Offline tests for Skydive Clone. No network, no real mouse/keyboard, no API key.

Run: .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import input_mac  # noqa: E402
from agent import ComputerAgent, VisionAgent, tool_args_to_action  # noqa: E402
from executor import Executor, action_to_dict  # noqa: E402
from safety import (  # noqa: E402
    AbortController,
    AbortedError,
    DeclinedError,
    SafetyGate,
    sensitive_reasons,
)

import Quartz  # noqa: E402


class FakeOverlay:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def cursor(self, x, y):
        self.calls.append(("cursor", round(x), round(y)))

    def note(self, text, x, y):
        self.calls.append(("note", text, round(x), round(y)))

    def highlight(self, *a, **k):
        self.calls.append(("highlight",))

    def clear(self):
        self.calls.append(("clear",))

    def hide(self):
        self.calls.append(("hide",))

    def show(self):
        self.calls.append(("show",))

    def close(self):
        pass


class FakeInput:
    """Records executor calls; no real OS input."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def move(self, x, y, duration=None):
        self.calls.append(("move", round(x), round(y)))

    def click(self, x, y, button="left", count=1, keys=None):
        self.calls.append(("click", round(x), round(y), button, count, list(keys or [])))

    def drag(self, path, keys=None):
        self.calls.append(("drag", [(round(x), round(y)) for x, y in path], list(keys or [])))

    def scroll(self, x, y, sx, sy, keys=None):
        self.calls.append(("scroll", round(x), round(y), sx, sy))

    def keypress(self, keys):
        self.calls.append(("keypress", list(keys)))

    def type_text(self, text):
        self.calls.append(("type", text))

    def wait(self, seconds):
        self.calls.append(("wait", seconds))


class RecordingMacInput(input_mac.MacInput):
    """Real Quartz event construction, but events are recorded instead of posted."""

    def __init__(self) -> None:
        super().__init__(move_duration=0, type_delay=0, click_hold=0)
        self.events: list = []
        self.scrolls: list[tuple] = []

    def _post(self, event):
        self.events.append(event)

    def _post_scroll(self, wheel_x, wheel_y, flags=0):
        self.scrolls.append((wheel_x, wheel_y, flags))


class InputBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_pos = input_mac.current_position
        input_mac.current_position = lambda: (0.0, 0.0)
        self.inp = RecordingMacInput()

    def tearDown(self) -> None:
        input_mac.current_position = self._orig_pos

    def _types(self):
        return [Quartz.CGEventGetType(e) for e in self.inp.events]

    def test_right_double_click_events(self) -> None:
        self.inp.click(100, 200, button="right", count=2, keys=["CMD"])
        types = self._types()
        self.assertEqual(
            types,
            [
                Quartz.kCGEventMouseMoved,
                Quartz.kCGEventRightMouseDown,
                Quartz.kCGEventRightMouseUp,
                Quartz.kCGEventRightMouseDown,
                Quartz.kCGEventRightMouseUp,
            ],
        )
        last = self.inp.events[-1]
        self.assertEqual(
            Quartz.CGEventGetIntegerValueField(last, Quartz.kCGMouseEventClickState), 2
        )
        flags = Quartz.CGEventGetFlags(self.inp.events[1])
        self.assertTrue(flags & Quartz.kCGEventFlagMaskCommand)

    def test_keypress_combo(self) -> None:
        self.inp.keypress(["CMD", "SPACE"])
        self.assertEqual(len(self.inp.events), 2)
        down = self.inp.events[0]
        self.assertTrue(Quartz.CGEventGetFlags(down) & Quartz.kCGEventFlagMaskCommand)
        self.assertEqual(
            Quartz.CGEventGetIntegerValueField(down, Quartz.kCGKeyboardEventKeycode), 49
        )

    def test_plain_keys_have_zero_flags(self) -> None:
        for keys in (["ENTER"], ["H"], ["SPACE"]):
            self.inp.events = []
            self.inp.keypress(keys)
            self.assertEqual(Quartz.CGEventGetFlags(self.inp.events[0]), 0, keys)
            self.assertEqual(Quartz.CGEventGetFlags(self.inp.events[1]), 0, keys)

    def test_keypress_aliases(self) -> None:
        for keys in (["ENTER"], ["ESC"], ["PAGE_DOWN"], ["ARROWUP"], ["CMD", "C"], ["BACKSPACE"]):
            self.inp.events = []
            self.inp.keypress(keys)
            self.assertEqual(len(self.inp.events), 2, keys)

    def test_unknown_key_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.inp.keypress(["NOTAKEY"])

    def test_type_text_chunking_and_unicode(self) -> None:
        self.inp.type_text("héllo 👋" + "x" * 50)
        self.assertEqual(len(self.inp.events) % 2, 0)
        self.assertGreaterEqual(len(self.inp.events), 4)

    def test_empty_type_noop(self) -> None:
        self.inp.type_text("")
        self.assertEqual(self.inp.events, [])

    def test_scroll_vertical_sign_and_chunking(self) -> None:
        self.inp.scroll(50, 60, 10, 200)
        wheel_x = sum(s[0] for s in self.inp.scrolls)
        wheel_y = sum(s[1] for s in self.inp.scrolls)
        self.assertEqual(wheel_x, 10)
        self.assertEqual(wheel_y, -200)  # positive API scroll_y (down) = negative CG wheel delta
        self.assertEqual(len(self.inp.scrolls), 8)
        # real event construction path
        self.inp._post_scroll(0, -10)
        self.assertIsNotNone(self.inp.events)

    def test_drag_releases_button(self) -> None:
        self.inp.drag([(0, 0), (60, 0)])
        types = self._types()
        self.assertEqual(types[0], Quartz.kCGEventMouseMoved)
        self.assertIn(Quartz.kCGEventLeftMouseDown, types)
        self.assertIn(Quartz.kCGEventLeftMouseDragged, types)
        self.assertEqual(types[-1], Quartz.kCGEventLeftMouseUp)

    def test_drag_releases_on_abort(self) -> None:
        calls = {"n": 0}

        def abort_check():
            calls["n"] += 1
            if calls["n"] > 5:
                raise AbortedError("stop")

        self.inp.abort_check = abort_check
        with self.assertRaises(AbortedError):
            self.inp.drag([(0, 0), (500, 0)])
        self.assertEqual(self._types()[-1], Quartz.kCGEventLeftMouseUp)


class ExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeInput()
        self.overlay = FakeOverlay()
        self.executor = Executor(
            self.fake,
            SafetyGate(auto_approve=True),
            overlay=self.overlay,
            point_width=1512,
            point_height=982,
            coord_scale=(2.0, 2.0),
        )

    def test_click_scales_retina_coordinates(self) -> None:
        desc = self.executor.perform({"type": "click", "x": 1000, "y": 600, "button": "left"})
        self.assertEqual(self.fake.calls[-1], ("click", 500, 300, "left", 1, []))
        self.assertIn("(500, 300)", desc)

    def test_coordinates_clamped(self) -> None:
        self.executor.perform({"type": "move", "x": 99999, "y": -50})
        self.assertEqual(self.fake.calls[-1], ("move", 1511, 0))

    def test_double_click_and_right_click(self) -> None:
        self.executor.perform({"type": "double_click", "x": 200, "y": 400})
        self.assertEqual(self.fake.calls[-1], ("click", 100, 200, "left", 2, []))
        self.executor.perform({"type": "click", "x": 200, "y": 400, "button": "right"})
        self.assertEqual(self.fake.calls[-1], ("click", 100, 200, "right", 1, []))

    def test_drag_and_scroll(self) -> None:
        self.executor.perform(
            {"type": "drag", "path": [{"x": 100, "y": 200}, {"x": 300, "y": 400}]}
        )
        self.assertEqual(self.fake.calls[-1], ("drag", [(50, 100), (150, 200)], []))
        self.executor.perform({"type": "scroll", "x": 400, "y": 400, "scroll_x": 0, "scroll_y": 300})
        self.assertEqual(self.fake.calls[-1], ("scroll", 200, 200, 0, 300))

    def test_type_and_keypress(self) -> None:
        self.executor.perform({"type": "type", "text": "hello"})
        self.assertEqual(self.fake.calls[-1], ("type", "hello"))
        self.executor.perform({"type": "keypress", "keys": ["CMD", "SPACE"]})
        self.assertEqual(self.fake.calls[-1], ("keypress", ["CMD", "SPACE"]))

    def test_screenshot_and_wait_and_unknown(self) -> None:
        self.assertEqual(self.executor.perform({"type": "screenshot"}), "screenshot")
        self.executor.perform({"type": "wait"})
        self.assertEqual(self.fake.calls[-1], ("wait", 1.0))
        self.assertIn("unsupported", self.executor.perform({"type": "levitate"}))

    def test_preview_scale_one(self) -> None:
        executor = Executor(self.fake, SafetyGate(auto_approve=True), coord_scale=(1.0, 1.0))
        executor.perform({"type": "click", "x": 500, "y": 300})
        self.assertEqual(self.fake.calls[-1], ("click", 500, 300, "left", 1, []))

    def test_hud_updates(self) -> None:
        self.executor.perform({"type": "click", "x": 200, "y": 400})
        self.assertIn(("cursor", 100, 200), self.overlay.calls)
        self.assertTrue(any(c[0] == "note" and "click left" in c[1] for c in self.overlay.calls))

    def test_action_to_dict_pydantic_like(self) -> None:
        class Model:
            def model_dump(self, exclude_none=True):
                return {"type": "click", "x": 1, "y": 2, "button": "left"}

        self.assertEqual(action_to_dict(Model())["type"], "click")
        self.assertEqual(action_to_dict({"type": "wait"}), {"type": "wait"})


class SafetyTests(unittest.TestCase):
    def test_sensitive_keywords(self) -> None:
        self.assertTrue(sensitive_reasons({"type": "type", "text": "Please send the email"}))
        self.assertTrue(sensitive_reasons({"type": "type", "text": "delete this file"}))
        self.assertTrue(sensitive_reasons({"type": "type", "text": "BUY 0.04 lots"}))
        self.assertEqual(sensitive_reasons({"type": "type", "text": "hello world"}), [])
        self.assertTrue(sensitive_reasons({"type": "keypress", "keys": ["CMD", "Q"]}))
        self.assertEqual(sensitive_reasons({"type": "keypress", "keys": ["CMD", "C"]}), [])

    def test_decline_raises(self) -> None:
        gate = SafetyGate(confirm_sensitive=True, auto_approve=False)
        orig = __builtins__["input"] if isinstance(__builtins__, dict) else __builtins__.input
        import builtins

        builtins.input = lambda prompt="": "n"  # type: ignore[assignment]
        try:
            with self.assertRaises(DeclinedError):
                gate.review({"type": "type", "text": "send it"})
        finally:
            builtins.input = orig  # type: ignore[assignment]

    def test_confirm_sensitive_disabled(self) -> None:
        gate = SafetyGate(confirm_sensitive=False, auto_approve=False)
        gate.review({"type": "type", "text": "delete everything"})  # no prompt, no raise

    def test_approver_callback(self) -> None:
        seen = []

        def approve(detail: str) -> bool:
            seen.append(detail)
            return True

        gate = SafetyGate(approver=approve)
        gate.review({"type": "type", "text": "send it"})
        self.assertEqual(len(seen), 1)
        self.assertIn("send", seen[0])

        deny = SafetyGate(approver=lambda detail: False)
        with self.assertRaises(DeclinedError):
            deny.review({"type": "type", "text": "send it"})
        with self.assertRaises(DeclinedError):
            deny.approve_safety_checks([SimpleNamespace(id="x", code="c", message="m")])
        deny.review({"type": "type", "text": "plain text"})  # safe actions don't ask

    def test_abort_controller(self) -> None:
        abort = AbortController()
        abort.check()  # not aborted
        abort.abort("test")
        with self.assertRaises(AbortedError):
            abort.check()
        self.assertTrue(abort.wait(0.05))
        abort.reset()
        abort.check()

    def test_mouse_takeover_filters(self) -> None:
        import time as _time

        orig = input_mac.LAST_SYNTHETIC
        input_mac.LAST_SYNTHETIC = _time.monotonic() - 10
        try:
            a = AbortController()
            a.ignore_rect = (400, 16, 1100, 190)
            a.handle_move(600, 500)
            a.handle_move(605, 503)
            a.handle_move(598, 496)
            self.assertFalse(a.aborted)  # small jitter ignored
            a.handle_click(600, 70)
            self.assertFalse(a.aborted)  # click inside bar region ignored
            a.handle_click(600, 500)
            self.assertTrue(a.aborted)  # click outside aborts

            b = AbortController()
            b.handle_move(200, 300)
            b.handle_move(240, 300)
            self.assertTrue(b.aborted)  # deliberate 40px move aborts

            c = AbortController()
            c.suppress(10)
            c.handle_click(200, 300)
            c.handle_move(0, 0)
            c.handle_move(999, 999)
            self.assertFalse(c.aborted)  # suppressed during grace window

            d = AbortController(mouse_takeover=False)
            d.handle_click(200, 300)
            d.handle_move(0, 0)
            d.handle_move(999, 999)
            self.assertFalse(d.aborted)
        finally:
            input_mac.LAST_SYNTHETIC = orig

    def test_bar_ignore_rect_covers_pill(self) -> None:
        from bar import bar_ignore_rect

        rect = bar_ignore_rect(1512)
        self.assertTrue(rect[0] <= 600 <= rect[2])
        self.assertTrue(rect[1] <= 75 <= rect[3])


class ConfigTests(unittest.TestCase):
    def test_default_type_mode_is_auto(self) -> None:
        self.assertEqual(config.Settings().type_mode, "auto")

    def test_instructions_native_vs_points(self) -> None:
        cap = SimpleNamespace(
            point_width=1512, point_height=982, native_width=3024, native_height=1964
        )
        native = config.build_instructions(config.Settings(), cap, "native")
        self.assertIn("3024x1964", native)
        points = config.build_instructions(config.Settings(), cap, "points")
        self.assertIn("1512x982", points)
        self.assertIn("1:1", points)
        custom = config.Settings(instructions="Save to ~/Desktop")
        self.assertIn("Save to ~/Desktop", config.build_instructions(custom, cap, "native"))


class FakeCapture:
    def __init__(self) -> None:
        self.point_width = 1512
        self.point_height = 982
        self.native_width = 3024
        self.native_height = 1964
        self.scale_x = 2.0
        self.scale_y = 2.0
        self.modes: list[str] = []

    def screenshot(self, mode: str = "native"):
        self.modes.append(mode)
        return SimpleNamespace(
            image_url="data:image/jpeg;base64,AAAA", width=16, height=16, captured_at=0.0
        )


class FakeResponses:
    def __init__(self, scripted) -> None:
        self.scripted = scripted
        self.requests: list[dict] = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return self.scripted[len(self.requests) - 1]


class FakeClient:
    def __init__(self, scripted) -> None:
        self.responses = FakeResponses(scripted)


def message_response(resp_id: str, text: str):
    return SimpleNamespace(
        id=resp_id,
        output=[{"type": "message", "content": [{"type": "output_text", "text": text}]}],
    )


def plan_response(resp_id: str, milestones=None):
    return message_response(
        resp_id,
        json.dumps(
            {
                "mode": "act",
                "answer": "",
                "milestones": list(milestones or ["Do the work", "Verify result"]),
            }
        ),
    )


def verify_response(resp_id: str, complete: bool = True, missing=None, summary: str = "Verified."):
    return message_response(
        resp_id,
        json.dumps(
            {
                "complete": complete,
                "missing": list(missing or []),
                "summary": summary,
            }
        ),
    )


def anthropic_text(content) -> SimpleNamespace:
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return SimpleNamespace(content=content)


def anthropic_plan(milestones=None) -> SimpleNamespace:
    return anthropic_text(
        json.dumps(
            {
                "mode": "act",
                "answer": "",
                "milestones": list(milestones or ["Do the work", "Verify result"]),
            }
        )
    )


def anthropic_verify(complete: bool = True, missing=None, summary: str = "Verified.") -> SimpleNamespace:
    return anthropic_text(
        json.dumps(
            {"complete": complete, "missing": list(missing or []), "summary": summary}
        )
    )


class FakeAnthropicMessages:
    def __init__(self, scripted) -> None:
        self.scripted = scripted
        self.requests: list[dict] = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return self.scripted[len(self.requests) - 1]


class FakeAnthropicClient:
    def __init__(self, scripted) -> None:
        self.messages = FakeAnthropicMessages(scripted)


class ComputerAgentTests(unittest.TestCase):
    def _make(self, mode="computer", scripted=None, auto_approve=True):
        settings = config.Settings(max_steps=5, settle_seconds=0.0, auto_approve=auto_approve)
        capture = FakeCapture()
        fake_in = FakeInput()
        overlay = FakeOverlay()
        if mode == "computer":
            scale = (2.0, 2.0)
        else:
            scale = (1.0, 1.0)
        executor = Executor(
            fake_in,
            SafetyGate(auto_approve=auto_approve),
            overlay=overlay,
            point_width=1512,
            point_height=982,
            coord_scale=scale,
        )
        client = FakeClient(scripted)
        abort = AbortController()
        agent = ComputerAgent(
            client, settings, capture, executor, SafetyGate(auto_approve=auto_approve),
            abort, overlay, mode=mode,
        )
        return agent, client, capture, fake_in, overlay

    def test_computer_tool_loop(self) -> None:
        call = SimpleNamespace(
            type="computer_call",
            call_id="call_1",
            actions=[
                {"type": "click", "x": 200, "y": 400, "button": "left", "keys": []},
                {"type": "type", "text": "hello"},
            ],
            action=None,
            pending_safety_checks=[],
        )
        scripted = [
            plan_response("plan_1", ["Click and type", "Verify result"]),
            SimpleNamespace(id="resp_1", output=[call]),
            message_response("resp_2", "All done."),
            verify_response("verify_1"),
        ]
        agent, client, capture, fake_in, overlay = self._make("computer", scripted)
        statuses = []
        agent.on_status = lambda kind, text: statuses.append((kind, text))
        result = agent.run("do the thing")

        self.assertEqual(result, "All done.")
        self.assertIn(("thinking", "Planning task…"), statuses)
        self.assertIn(("thinking", "Step 1: thinking…"), statuses)
        self.assertIn(("acting", "click left at (100, 200)"), statuses)
        self.assertIn(("acting", 'type "hello"'), statuses)
        self.assertIn(("thinking", "Checking completion…"), statuses)
        self.assertEqual(capture.modes, ["native", "native"])
        self.assertEqual(fake_in.calls[0], ("click", 100, 200, "left", 1, []))
        self.assertEqual(fake_in.calls[1], ("type", "hello"))
        self.assertIn(("hide",), overlay.calls)

        plan = client.responses.requests[0]
        self.assertNotIn("tools", plan)
        self.assertIn("Return the plan JSON", plan["input"][0]["content"][0]["text"])

        first = client.responses.requests[1]
        self.assertEqual(first["tools"], [{"type": "computer"}])
        self.assertEqual(first["model"], config.DEFAULT_MODEL)
        self.assertNotIn("previous_response_id", first)
        self.assertIn("input_image", first["input"][0]["content"][1]["type"])
        self.assertEqual(first["input"][0]["content"][1]["detail"], "original")
        self.assertIn("Click and type", first["input"][0]["content"][0]["text"])

        second = client.responses.requests[2]
        self.assertEqual(second["previous_response_id"], "resp_1")
        out_item = second["input"][0]
        self.assertEqual(out_item["type"], "computer_call_output")
        self.assertEqual(out_item["call_id"], "call_1")
        self.assertEqual(out_item["output"]["type"], "computer_screenshot")
        self.assertEqual(out_item["output"]["detail"], "original")
        self.assertTrue(out_item["output"]["image_url"].startswith("data:image/jpeg;base64,"))

        verify = client.responses.requests[3]
        self.assertNotIn("tools", verify)
        self.assertIn("Is the entire task complete?", verify["input"][0]["content"][0]["text"])

    def test_premature_done_rejected_then_continues(self) -> None:
        call = SimpleNamespace(
            type="computer_call",
            call_id="call_1",
            actions=[{"type": "type", "text": "hello"}],
            pending_safety_checks=[],
        )
        scripted = [
            plan_response("plan_1", ["Type hello", "Verify hello"]),
            message_response("done_1", "Already done"),
            verify_response("verify_1", complete=False, missing=["Text not typed"]),
            SimpleNamespace(id="resp_2", output=[call]),
            message_response("done_2", "Typed hello"),
            verify_response("verify_2", complete=True),
        ]
        agent, client, capture, fake_in, overlay = self._make("computer", scripted)
        result = agent.run("Do a thing")
        self.assertEqual(result, "Typed hello")
        self.assertEqual(fake_in.calls, [("type", "hello")])
        hinted = client.responses.requests[3]["input"][0]["content"][0]["text"]
        self.assertIn("NOT complete", hinted)
        self.assertIn("Text not typed", hinted)

    def test_legacy_action_field_and_safety_checks(self) -> None:
        check = SimpleNamespace(id="sc_1", code="risky", message="Check this")
        call = SimpleNamespace(
            type="computer_call",
            call_id="call_legacy",
            action={"type": "click", "x": 10, "y": 20, "button": "left"},
            pending_safety_checks=[check],
        )
        scripted = [
            plan_response("plan_1"),
            SimpleNamespace(id="resp_1", output=[call]),
            message_response("resp_2", "Done."),
            verify_response("verify_1"),
        ]
        agent, client, capture, fake_in, overlay = self._make("computer", scripted)
        result = agent.run("task")
        self.assertEqual(result, "Done.")
        out_item = client.responses.requests[2]["input"][0]
        self.assertEqual(
            out_item["acknowledged_safety_checks"],
            [{"id": "sc_1", "code": "risky", "message": "Check this"}],
        )
        self.assertEqual(fake_in.calls[0], ("click", 5, 10, "left", 1, []))

    def test_preview_tool_uses_points(self) -> None:
        call = SimpleNamespace(
            type="computer_call",
            call_id="call_1",
            actions=[{"type": "click", "x": 500, "y": 300, "button": "left"}],
            pending_safety_checks=[],
        )
        scripted = [
            plan_response("plan_1"),
            SimpleNamespace(id="resp_1", output=[call]),
            message_response("resp_2", "Done."),
            verify_response("verify_1"),
        ]
        agent, client, capture, fake_in, overlay = self._make("preview", scripted)
        result = agent.run("task")
        self.assertEqual(result, "Done.")
        self.assertEqual(capture.modes, ["points", "points"])
        self.assertEqual(fake_in.calls[0], ("click", 500, 300, "left", 1, []))
        tool = client.responses.requests[1]["tools"][0]
        self.assertEqual(tool["type"], "computer_use_preview")
        self.assertEqual(tool["display_width"], 1512)
        self.assertEqual(tool["display_height"], 982)
        self.assertEqual(tool["environment"], "mac")
        self.assertNotIn("detail", client.responses.requests[2]["input"][0]["output"])

    def test_max_steps_stops(self) -> None:
        call = SimpleNamespace(
            type="computer_call",
            call_id="call_1",
            actions=[{"type": "wait"}],
            pending_safety_checks=[],
        )
        scripted = [plan_response("plan_1")] + [
            SimpleNamespace(id=f"resp_{i}", output=[call]) for i in range(5)
        ]
        agent, client, capture, fake_in, overlay = self._make("computer", scripted)
        result = agent.run("never finishes")
        self.assertIn("stopped after 5 steps", result)
        self.assertEqual(len(client.responses.requests), 6)  # plan + 5 steps

    def test_abort_before_step(self) -> None:
        agent, client, capture, fake_in, overlay = self._make(
            "computer", [message_response("r", "unused")]
        )
        agent.abort.abort("test stop")
        with self.assertRaises(AbortedError):
            agent.run("task")
        self.assertEqual(client.responses.requests, [])


class VisionAgentTests(unittest.TestCase):
    def test_tool_args_mapping(self) -> None:
        a = tool_args_to_action({"action": "click", "x": 1, "y": 2}, 100, 100)
        self.assertEqual(a["type"], "click")
        a = tool_args_to_action({"action": "right_click", "x": 1, "y": 2}, 100, 100)
        self.assertEqual(a["button"], "right")
        a = tool_args_to_action({"action": "drag", "x": 1, "y": 2, "x2": 3, "y2": 4}, 100, 100)
        self.assertEqual(a["path"], [{"x": 1, "y": 2}, {"x": 3, "y": 4}])
        a = tool_args_to_action({"action": "scroll", "scroll_y": 50}, 100, 100)
        self.assertEqual((a["x"], a["y"], a["scroll_y"]), (50, 50, 50))
        a = tool_args_to_action({"action": "keypress", "keys": ["CMD", "C"]}, 100, 100)
        self.assertEqual(a["keys"], ["CMD", "C"])
        with self.assertRaises(ValueError):
            tool_args_to_action({"action": "fly"}, 100, 100)

    def test_vision_loop(self) -> None:
        fc = SimpleNamespace(
            type="function_call",
            name="computer",
            arguments=json.dumps({"action": "click", "x": 50, "y": 60}),
            call_id="fc_1",
        )
        settings = config.Settings(vision_model="gpt-5.4", max_steps=4, settle_seconds=0.0)
        capture = FakeCapture()
        fake_in = FakeInput()
        overlay = FakeOverlay()
        executor = Executor(
            fake_in,
            SafetyGate(auto_approve=True),
            overlay=overlay,
            point_width=1512,
            point_height=982,
            coord_scale=(1.0, 1.0),
        )
        client = FakeClient(
            [
                plan_response("plan_1", ["Click the target", "Verify result"]),
                SimpleNamespace(id="resp_1", output=[fc]),
                message_response("resp_2", "Done via vision."),
                verify_response("verify_1"),
            ]
        )
        agent = VisionAgent(
            client, settings, capture, executor, SafetyGate(auto_approve=True),
            AbortController(), overlay,
        )
        result = agent.run("task")
        self.assertEqual(result, "Done via vision.")
        self.assertEqual(fake_in.calls[0], ("click", 50, 60, "left", 1, []))
        self.assertEqual(capture.modes, ["points", "points"])
        self.assertNotIn("tools", client.responses.requests[0])
        first = client.responses.requests[1]
        self.assertEqual(first["model"], "gpt-5.4")
        self.assertEqual(first["tools"][0]["name"], "computer")
        second = client.responses.requests[2]
        self.assertEqual(second["previous_response_id"], "resp_1")
        self.assertEqual(second["input"][0]["type"], "function_call_output")
        self.assertEqual(second["input"][0]["call_id"], "fc_1")
        self.assertEqual(second["input"][1]["role"], "user")
        self.assertIn("input_image", [c["type"] for c in second["input"][1]["content"]])
        self.assertNotIn("tools", client.responses.requests[3])


class AnthropicAgentTests(unittest.TestCase):
    def _make(self, scripted, settings=None):
        from anthropic_agent import AnthropicAgent

        settings = settings or config.Settings(
            provider="anthropic",
            anthropic_model="deepseek-v4.1-flash",
            max_steps=4,
            settle_seconds=0.0,
        )
        capture = FakeCapture()
        fake_in = FakeInput()
        overlay = FakeOverlay()
        executor = Executor(
            fake_in,
            SafetyGate(auto_approve=True),
            overlay=overlay,
            point_width=1512,
            point_height=982,
            coord_scale=(1.0, 1.0),
        )
        client = FakeAnthropicClient(scripted)
        agent = AnthropicAgent(
            client, settings, capture, executor, SafetyGate(auto_approve=True),
            AbortController(), overlay,
        )
        return agent, client, capture, fake_in, overlay

    def test_anthropic_loop_and_message_shape(self) -> None:
        blocks = [
            {"type": "text", "text": "Clicking the button."},
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "computer",
                "input": {"action": "click", "x": 50, "y": 60},
            },
        ]
        scripted = [
            anthropic_plan(["Click the button", "Verify result"]),
            SimpleNamespace(content=blocks),
            anthropic_text("Done via anthropic."),
            anthropic_verify(),
        ]
        agent, client, capture, fake_in, overlay = self._make(scripted)
        result = agent.run("click the thing")

        self.assertEqual(result, "Done via anthropic.")
        self.assertEqual(capture.modes, ["points", "points"])
        self.assertEqual(fake_in.calls[0], ("click", 50, 60, "left", 1, []))
        self.assertIn(("hide",), overlay.calls)

        plan_req = client.messages.requests[0]
        self.assertNotIn("tools", plan_req)
        self.assertIn("Return the plan JSON", plan_req["messages"][0]["content"][1]["text"])

        first = client.messages.requests[1]
        self.assertEqual(first["model"], "deepseek-v4.1-flash")
        self.assertEqual(first["max_tokens"], 4096)
        self.assertEqual(first["tools"][0]["name"], "computer")
        self.assertIn("input_schema", first["tools"][0])
        first_user = first["messages"][0]
        self.assertEqual(first_user["role"], "user")
        image = first_user["content"][0]
        self.assertEqual(image["type"], "image")
        self.assertEqual(image["source"]["type"], "base64")
        self.assertEqual(image["source"]["media_type"], "image/jpeg")
        self.assertEqual(image["source"]["data"], "AAAA")
        action_text = first_user["content"][1]["text"]
        self.assertIn("click the thing", action_text)
        self.assertIn("Click the button", action_text)
        session_a = first["extra_headers"]["x-opencode-session"]
        self.assertGreaterEqual(len(session_a), 16)
        self.assertEqual(plan_req["extra_headers"]["x-opencode-session"], session_a)

        second = client.messages.requests[2]
        self.assertEqual(second["extra_headers"]["x-opencode-session"], session_a)
        roles = [m["role"] for m in second["messages"]]
        self.assertEqual(roles, ["user", "assistant", "user"])
        assistant = second["messages"][1]["content"]
        self.assertEqual(assistant[1]["type"], "tool_use")
        self.assertEqual(assistant[1]["id"], "toolu_1")
        user2 = second["messages"][2]["content"]
        self.assertEqual(user2[0]["type"], "tool_result")
        self.assertEqual(user2[0]["tool_use_id"], "toolu_1")
        self.assertIn("ok:", user2[0]["content"])
        self.assertEqual(user2[1]["type"], "image")
        self.assertEqual(user2[2]["type"], "text")
        verify_req = client.messages.requests[3]
        self.assertNotIn("tools", verify_req)
        self.assertIn("Is the entire task complete?", verify_req["messages"][0]["content"][1]["text"])

    def test_anthropic_unknown_tool_and_action_error(self) -> None:
        scripted = [
            anthropic_plan(),
            SimpleNamespace(
                content=[
                    {"type": "tool_use", "id": "t1", "name": "teleport", "input": {}},
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "computer",
                        "input": {"action": "fly"},
                    },
                ]
            ),
            anthropic_text("recovered"),
            anthropic_verify(),
        ]
        agent, client, capture, fake_in, overlay = self._make(scripted)
        result = agent.run("weird actions")
        self.assertEqual(result, "recovered")
        user2 = client.messages.requests[2]["messages"][2]["content"]
        self.assertTrue(user2[0]["is_error"])
        self.assertIn("unknown tool", user2[0]["content"])
        self.assertIn("error:", user2[1]["content"])

    def test_anthropic_premature_done_rejected(self) -> None:
        scripted = [
            anthropic_plan(["Type hello", "Verify hello"]),
            anthropic_text("Already done"),
            anthropic_verify(complete=False, missing=["Text not typed"]),
            SimpleNamespace(
                content=[
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "computer",
                        "input": {"action": "type", "text": "hello"},
                    }
                ]
            ),
            anthropic_text("Typed hello"),
            anthropic_verify(complete=True),
        ]
        agent, client, capture, fake_in, overlay = self._make(scripted)
        result = agent.run("Do the thing")
        self.assertEqual(result, "Typed hello")
        self.assertEqual(fake_in.calls, [("type", "hello")])
        hint = next(
            m["content"]
            for r in client.messages.requests
            for m in r["messages"]
            if isinstance(m.get("content"), list)
            and any(
                isinstance(c, dict) and "NOT complete" in c.get("text", "")
                for c in m["content"]
            )
        )
        self.assertEqual(hint[0]["type"], "image")
        self.assertIn("NOT complete", hint[1]["text"])
        self.assertIn("Text not typed", hint[1]["text"])

    def test_anthropic_error_mapping(self) -> None:
        from anthropic_agent import friendly_anthropic_error

        class Dummy(Exception):
            status_code = 401
            message = "bad token"

        msg = friendly_anthropic_error(Dummy())
        self.assertIn("credentials", msg)
        self.assertNotIn("bad token", msg.split(":")[0])
        self.assertIn("bad token", msg)

        class Dummy404(Dummy):
            status_code = 404
            message = "no model"

        self.assertIn("ANTHROPIC_BASE_URL", friendly_anthropic_error(Dummy404()))

    def test_anthropic_max_steps(self) -> None:
        call = {"type": "tool_use", "id": "t", "name": "computer", "input": {"action": "wait"}}
        scripted = [anthropic_plan()] + [
            SimpleNamespace(content=[call]) for _ in range(4)
        ]
        agent, client, capture, fake_in, overlay = self._make(scripted)
        result = agent.run("never ends")
        self.assertIn("stopped after 4 steps", result)
        self.assertEqual(len(client.messages.requests), 5)  # plan + 4 steps

    def test_anthropic_abort(self) -> None:
        agent, client, capture, fake_in, overlay = self._make(
            [SimpleNamespace(content=[{"type": "text", "text": "unused"}])]
        )
        agent.abort.abort("stop")
        with self.assertRaises(AbortedError):
            agent.run("task")
        self.assertEqual(client.messages.requests, [])


class ProviderTests(unittest.TestCase):
    def test_openai_placeholder_ignored(self) -> None:
        s = config.Settings(api_key=config.OPENAI_KEY_PLACEHOLDER)
        self.assertFalse(config.openai_key_configured(s))
        s2 = config.Settings(api_key="sk-proj-realkey1234567890")
        self.assertTrue(config.openai_key_configured(s2))
        # An Anthropic/opencode token mistakenly stored as OPENAI_API_KEY is not an OpenAI key.
        s3 = config.Settings(api_key="oc_sk_notanopenaiKey", anthropic_auth_token="oc_sk_notanopenaiKey")
        self.assertFalse(config.openai_key_configured(s3))
        self.assertEqual(config.resolve_provider(s3), "anthropic")

    def test_provider_auto_resolution(self) -> None:
        placeholder = config.Settings(
            api_key=config.OPENAI_KEY_PLACEHOLDER, anthropic_auth_token="tok"
        )
        self.assertEqual(config.resolve_provider(placeholder), "anthropic")
        both = config.Settings(api_key="sk-proj-realkey", anthropic_auth_token="tok")
        self.assertEqual(config.resolve_provider(both), "openai")
        forced = config.Settings(provider="anthropic", api_key="sk-proj-realkey")
        self.assertEqual(config.resolve_provider(forced), "anthropic")
        none = config.Settings()
        self.assertEqual(config.resolve_provider(none), "openai")
        api_key_only = config.Settings(anthropic_api_key="sk-ant-x")
        self.assertEqual(config.resolve_provider(api_key_only), "anthropic")

    def test_anthropic_model_suffix_stripped(self) -> None:
        import os as _os

        old = {k: _os.environ.get(k) for k in ("SKYDIVE_ANTHROPIC_MODEL", "ANTHROPIC_MODEL")}
        try:
            _os.environ.pop("SKYDIVE_ANTHROPIC_MODEL", None)
            _os.environ["ANTHROPIC_MODEL"] = "deepseek-v4.1-flash[1m]"
            s = config.Settings.from_env()
            self.assertEqual(s.anthropic_model, "deepseek-v4.1-flash")
        finally:
            for k, v in old.items():
                if v is None:
                    _os.environ.pop(k, None)
                else:
                    _os.environ[k] = v

    def test_split_data_url(self) -> None:
        from screen import split_data_url

        mime, data = split_data_url("data:image/png;base64,QUJD")
        self.assertEqual((mime, data), ("image/png", "QUJD"))
        mime, data = split_data_url("data:image/jpeg;base64,AAAA")
        self.assertEqual((mime, data), ("image/jpeg", "AAAA"))

    def test_cli_provider_model_routing(self) -> None:
        import skydive

        settings = config.Settings(provider="anthropic")
        args = skydive.parse_args(
            ["--provider", "anthropic", "--model", "deepseek-v4.1-flash", "do", "stuff"]
        )
        skydive.apply_cli(settings, args)
        self.assertEqual(settings.provider, "anthropic")
        self.assertEqual(settings.anthropic_model, "deepseek-v4.1-flash")
        self.assertEqual(settings.model, "deepseek-v4.1-flash")

        openai_settings = config.Settings(api_key="sk-proj-realkey")
        args2 = skydive.parse_args(["--model", "gpt-5.4", "task"])
        skydive.apply_cli(openai_settings, args2)
        self.assertEqual(openai_settings.model, "gpt-5.4")
        self.assertEqual(openai_settings.anthropic_model, config.DEFAULT_ANTHROPIC_MODEL)

        bar_settings = config.Settings()
        args3 = skydive.parse_args(["--bar", "--hud"])
        skydive.apply_cli(bar_settings, args3)
        self.assertTrue(bar_settings.bar)
        self.assertTrue(bar_settings.hud)

    def test_session_id_per_run(self) -> None:
        class Empty:
            def __init__(self):
                self.requests = []

            def create(self, **kwargs):
                self.requests.append(kwargs)
                if "Return the plan JSON" in str(kwargs.get("messages", "")):
                    plan = json.dumps({"mode": "answer", "answer": "hi", "milestones": []})
                    return SimpleNamespace(content=[{"type": "text", "text": plan}])
                return SimpleNamespace(content=[{"type": "text", "text": "hi"}])

        from anthropic_agent import AnthropicAgent

        client = SimpleNamespace(messages=Empty())
        cap = FakeCapture()
        ex = Executor(FakeInput(), SafetyGate(auto_approve=True), coord_scale=(1.0, 1.0))
        agent = AnthropicAgent(
            client, config.Settings(max_steps=1, settle_seconds=0.0), cap, ex,
            SafetyGate(auto_approve=True), AbortController(),
        )
        agent.run("a")
        agent.run("b")
        ids = [r["extra_headers"]["x-opencode-session"] for r in client.messages.requests]
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])


if __name__ == "__main__":
    unittest.main()
