"""Offline tests for OpenSkydive-style direct commands, OCR labels and safety modes."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import commands  # noqa: E402
import config  # noqa: E402
import labels  # noqa: E402
import mac_apps  # noqa: E402
from direct import try_direct  # noqa: E402
from errors import DirectError, LabelError  # noqa: E402
from executor import Executor  # noqa: E402
from safety import (  # noqa: E402
    DeclinedError,
    SafetyBlockedError,
    SafetyGate,
)


class FakeInput:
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


class FakeOverlay:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def ensure(self):
        self.calls.append(("ensure",))

    def cursor(self, x, y):
        self.calls.append(("cursor", round(x), round(y)))

    def note(self, text, x, y):
        self.calls.append(("note", text, round(x), round(y)))

    def marker(self, shape, **fields):
        self.calls.append(("marker", shape, fields))

    def clear(self):
        self.calls.append(("clear",))

    def hide(self):
        self.calls.append(("hide",))

    def show(self):
        self.calls.append(("show",))


class FakeImage:
    size = (200, 100)


class FakeCapture:
    point_width = 200
    point_height = 100
    scale_x = 2.0
    scale_y = 2.0

    def __init__(self) -> None:
        self.grabs = 0

    def grab(self, mode="points"):
        self.grabs += 1
        return FakeImage()


def scene_reader(targets):
    def reader(image, width, height):
        return targets

    return reader


class CommandParserTests(unittest.TestCase):
    def test_explicit_sequence_with_quoted_then(self) -> None:
        parsed = commands.parse('Click Title then type "Sunday ideas then click Star"')
        self.assertIsNotNone(parsed)
        self.assertEqual([c.action for c in parsed], ["click", "type"])
        self.assertEqual(parsed[0].name, "Title")
        self.assertEqual(parsed[1].text, "Sunday ideas then click Star")

    def test_partial_sequence_rejected(self) -> None:
        self.assertIsNone(commands.parse("Click Star then fly away"))

    def test_polite_request(self) -> None:
        polite = commands.parse_polite("Could you click the Star button?")
        self.assertIsNotNone(polite)
        self.assertEqual(polite.action, "click")
        self.assertEqual(polite.name, "the Star button")
        self.assertIsNone(commands.parse_polite("Can you click Star and type x?"))
        self.assertIsNone(commands.parse_polite("Can you send the email?"))

    def test_chord_parsing(self) -> None:
        self.assertEqual(commands.parse_chord("command+f"), ["CMD", "F"])
        self.assertEqual(commands.parse_chord("cmd+shift+t"), ["CMD", "SHIFT", "T"])
        self.assertEqual(commands.parse_chord("enter"), ["RETURN"])
        with self.assertRaises(ValueError):
            commands.parse_chord("superfly+x")

    def test_restricted_app_open_is_not_parsed(self) -> None:
        self.assertIsNone(commands.parse("open Terminal"))
        self.assertIsNone(commands.parse("open ../evil"))
        self.assertIsNotNone(commands.parse("open Notes"))


class LabelTests(unittest.TestCase):
    def _scene(self, *names):
        targets = []
        for i, name in enumerate(names, 1):
            targets.append(labels.Target(i, name, 10, 20 * i, 80, 16))
        return labels.Scene(targets, 1000, 800)

    def test_exact_match_variants_and_ambiguity(self) -> None:
        scene = self._scene("Save", "Save button", "Café")
        self.assertEqual(labels.match("Save", scene).label, "Save")
        self.assertEqual(labels.match("Save button", scene, literal=True).label, "Save button")
        self.assertEqual(labels.match("the Save", scene, literal=False).label, "Save")
        self.assertEqual(labels.match("Café", scene).label, "Café")
        with self.assertRaises(LabelError):
            labels.match("the Save button", scene, literal=False)
        self.assertIsNone(labels.match("button", scene, literal=False))

    def test_loose_find(self) -> None:
        scene = self._scene("Star", "Star icon")
        self.assertEqual(scene.find("Star").label, "Star")
        ambiguous = self._scene("Star icon", "Star bar")
        with self.assertRaises(LabelError):
            ambiguous.find("Star")
        exact = self._scene("Star", "Color")
        self.assertEqual(exact.find("star").label, "Star")
        self.assertEqual(exact.find("Col").label, "Color")
        with self.assertRaises(LabelError):
            exact.find("Missing")

    def test_restricted_identities(self) -> None:
        self.assertTrue(mac_apps.restricted_identity("Terminal"))
        self.assertTrue(mac_apps.restricted_identity("com.apple.Terminal"))
        self.assertTrue(mac_apps.restricted_identity("System Settings"))
        self.assertFalse(mac_apps.restricted_identity("Notes"))


class SafetyModeTests(unittest.TestCase):
    def test_assist_review_rules(self) -> None:
        gate = SafetyGate(mode="assist")
        self.assertFalse(gate.needs_review({"type": "move", "x": 1, "y": 2}, direct=True))
        self.assertFalse(gate.needs_review({"type": "scroll", "x": 1, "y": 2}, direct=True))
        self.assertFalse(
            gate.needs_review({"type": "keypress", "keys": ["CMD", "F"]}, direct=True)
        )
        self.assertFalse(gate.needs_review({"type": "keypress", "keys": ["LEFT"]}, direct=True))
        self.assertTrue(gate.needs_review({"type": "keypress", "keys": ["CMD", "Q"]}, direct=True))
        self.assertTrue(gate.needs_review({"type": "click", "x": 1, "y": 2}, direct=True))
        self.assertTrue(gate.needs_review({"type": "type", "text": "hi"}, direct=True))
        self.assertFalse(gate.needs_review({"type": "open", "text": "Notes"}, direct=True))
        self.assertTrue(gate.needs_review({"type": "open", "text": "Notes"}, direct=False))

    def test_review_requires_approval_for_plain_click(self) -> None:
        seen = []
        gate = SafetyGate(mode="review", approver=lambda detail: seen.append(detail) or False)
        with self.assertRaises(DeclinedError):
            gate.review({"type": "click", "x": 10, "y": 10})
        self.assertEqual(len(seen), 1)

    def test_guide_mode_converts_click_to_mark(self) -> None:
        fake = FakeInput()
        overlay = FakeOverlay()
        ex = Executor(fake, SafetyGate(mode="guide", auto_approve=True), overlay=overlay,
                      point_width=200, point_height=100, coord_scale=(1.0, 1.0))
        desc = ex.perform({"type": "click", "x": 50, "y": 60})
        self.assertIn("guide", desc)
        self.assertEqual(fake.calls, [])
        self.assertTrue(any(c[0] == "marker" and c[1] == "circle" for c in overlay.calls))

    def test_restricted_app_guard_blocks_even_when_auto_approved(self) -> None:
        fake = FakeInput()
        gate = SafetyGate(mode="review", auto_approve=True, app_guard=lambda: ("Terminal", "com.apple.Terminal"))
        ex = Executor(fake, gate, point_width=200, point_height=100)
        with self.assertRaises(SafetyBlockedError):
            ex.perform({"type": "click", "x": 10, "y": 10})
        self.assertEqual(fake.calls, [])

        allowed = SafetyGate(mode="review", auto_approve=True, app_guard=lambda: ("Notes", "com.apple.Notes"))
        ex2 = Executor(fake, allowed, point_width=200, point_height=100)
        ex2.perform({"type": "click", "x": 10, "y": 10})
        self.assertEqual(len(fake.calls), 1)


class DirectRunnerTests(unittest.TestCase):
    def _make(self, mode="review", auto_approve=True, scale=(2.0, 2.0)):
        fake = FakeInput()
        overlay = FakeOverlay()
        ex = Executor(
            fake,
            SafetyGate(mode=mode, auto_approve=auto_approve),
            overlay=overlay,
            point_width=200,
            point_height=100,
            coord_scale=scale,
        )
        capture = FakeCapture()
        return fake, overlay, ex, capture

    def test_click_label_runs_without_scale_double_division(self) -> None:
        fake, overlay, ex, capture = self._make()
        targets = [labels.Target(1, "Star", 100, 40, 40, 20)]
        outcome = try_direct(
            "Click Star", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader(targets),
        )
        self.assertIsNotNone(outcome)
        self.assertFalse(outcome.has_markers)
        self.assertIn("Finished", outcome.text)
        self.assertEqual(fake.calls[-1], ("click", 120, 50, "left", 1, []))
        self.assertIn(("hide",), overlay.calls)

    def test_type_does_not_capture_or_ocr(self) -> None:
        fake, overlay, ex, capture = self._make()
        calls = []

        def reader(*args):
            calls.append(args)
            return []

        outcome = try_direct(
            'type "hello"', capture=capture, executor=ex, overlay=overlay, label_reader=reader
        )
        self.assertIsNotNone(outcome)
        self.assertEqual(fake.calls[-1], ("type", "hello"))
        self.assertEqual(capture.grabs, 0)
        self.assertEqual(calls, [])

    def test_sequence_press_scroll_and_drag(self) -> None:
        fake, overlay, ex, capture = self._make()
        targets = [
            labels.Target(1, "Title", 10, 10, 40, 20),
            labels.Target(2, "Star", 100, 50, 40, 20),
        ]
        outcome = try_direct(
            "draw an arrow from Title to Star", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader(targets),
        )
        self.assertTrue(outcome.has_markers)
        self.assertEqual(fake.calls, [])
        self.assertTrue(any(c[0] == "marker" and c[1] == "arrow" for c in overlay.calls))

        outcome = try_direct(
            "press command+f then scroll down", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader([]),
        )
        self.assertIn("2 steps", outcome.text)
        self.assertEqual(fake.calls[0], ("keypress", ["CMD", "F"]))
        self.assertEqual(fake.calls[1], ("scroll", 100, 50, 0, 420))

    def test_polite_exact_label_shortcut_and_fallback(self) -> None:
        fake, overlay, ex, capture = self._make()
        targets = [labels.Target(1, "Star", 100, 40, 40, 20)]
        outcome = try_direct(
            "Could you click the Star button?", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader(targets),
        )
        self.assertIsNotNone(outcome)
        self.assertEqual(fake.calls[-1][0], "click")

        fake.calls.clear()
        off = try_direct(
            "Could you click the Star button?", capture=capture, executor=ex, overlay=overlay,
            prefer_exact_labels=False, label_reader=scene_reader(targets),
        )
        self.assertIsNone(off)
        self.assertEqual(fake.calls, [])

        custom = try_direct(
            "Could you click the Star button?", capture=capture, executor=ex, overlay=overlay,
            has_instructions=True, label_reader=scene_reader(targets),
        )
        self.assertIsNone(custom)

        missing = try_direct(
            "Could you click the Star button?", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader([labels.Target(1, "Color", 10, 10, 20, 20)]),
        )
        self.assertIsNone(missing)

    def test_explicit_missing_label_raises_and_ambiguous_polite_raises(self) -> None:
        fake, overlay, ex, capture = self._make()
        with self.assertRaises(DirectError):
            try_direct(
                "Click Missing", capture=capture, executor=ex, overlay=overlay,
                label_reader=scene_reader([]),
            )
        with self.assertRaises(LabelError):
            try_direct(
                "Could you click Star?", capture=capture, executor=ex, overlay=overlay,
                label_reader=scene_reader([labels.Target(1, "Star", 1, 1, 5, 5), labels.Target(2, "Star", 50, 50, 5, 5)]),
            )

    def test_markers_clear_and_review_denial(self) -> None:
        fake, overlay, ex, capture = self._make()
        targets = [labels.Target(1, "Color", 100, 40, 40, 20)]
        outcome = try_direct(
            "Circle Color", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader(targets),
        )
        self.assertTrue(outcome.has_markers)
        self.assertTrue(any(c[0] == "marker" and c[1] == "circle" for c in overlay.calls))

        outcome = try_direct(
            "Clear marks", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader(targets),
        )
        self.assertFalse(outcome.has_markers)

        denied = SafetyGate(mode="review", approver=lambda detail: False)
        fake2 = FakeInput()
        ex2 = Executor(fake2, denied, overlay=FakeOverlay(), point_width=200, point_height=100)
        with self.assertRaises(DeclinedError):
            try_direct(
                "Click Color", capture=capture, executor=ex2, label_reader=scene_reader(targets)
            )
        self.assertEqual(fake2.calls, [])

    def test_guide_direct_click_draws_instead_of_clicking(self) -> None:
        fake, overlay, ex, capture = self._make(mode="guide")
        targets = [labels.Target(1, "Star", 100, 40, 40, 20)]
        outcome = try_direct(
            "Click Star", capture=capture, executor=ex, overlay=overlay,
            label_reader=scene_reader(targets),
        )
        self.assertTrue(outcome.has_markers)
        self.assertEqual(fake.calls, [])
        self.assertTrue(any(c[0] == "marker" for c in overlay.calls))


class ConfigModeTests(unittest.TestCase):
    def test_cli_mode_flags(self) -> None:
        import skydive

        settings = config.Settings()
        args = skydive.parse_args(["--mode", "assist", "--no-exact-labels", "--no-direct"])
        skydive.apply_cli(settings, args)
        self.assertEqual(settings.mode, "assist")
        self.assertFalse(settings.prefer_exact_labels)
        self.assertFalse(settings.direct)

    def test_vision_ocr_smoke(self) -> None:
        try:
            import Vision  # noqa: F401
        except Exception:
            self.skipTest("pyobjc-framework-Vision not installed")
        try:
            from PIL import Image, ImageDraw, ImageFont

            from vision_ocr import recognize
        except Exception as exc:
            self.skipTest(f"OCR unavailable: {exc}")
        img = Image.new("RGB", (800, 300), "white")
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.load_default(size=64)
        except Exception:
            font = None
        draw.text((40, 80), "Star", fill="black", font=font)
        targets = recognize(img, 800, 300)
        self.assertTrue(targets)
        self.assertTrue(any("star" in t.label.lower() for t in targets))


if __name__ == "__main__":
    unittest.main()
