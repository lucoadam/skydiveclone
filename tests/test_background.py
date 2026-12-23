"""Background routing, isolation and cancellation. No live apps or external URLs."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import commands
import skydive
from background import BackgroundBrowser, BackgroundTarget
from background_mac import BackgroundWindow
from config import Settings, build_instructions
from direct import try_direct
from errors import DirectError
from executor import Executor
from overlay import Overlay
from safety import AbortController, AbortedError, DeclinedError, SafetyBlockedError, SafetyGate


class RoutingTests(unittest.TestCase):
    def test_desktop_stays_default_and_environment_can_be_overridden(self):
        settings = Settings()
        skydive.apply_cli(settings, skydive.parse_args([]))
        self.assertFalse(settings.background)
        self.assertTrue(settings.mouse_takeover)
        with patch.dict(os.environ, SKYDIVE_BACKGROUND="1"):
            settings = Settings.from_env()
        self.assertTrue(settings.background)
        skydive.apply_cli(settings, skydive.parse_args(["--desktop"]))
        self.assertFalse(settings.background)
        self.assertTrue(settings.mouse_takeover)

    def test_background_app_does_not_follow_foreground(self):
        settings = Settings()
        skydive.apply_cli(settings, skydive.parse_args(["--background-app", "TextEdit"]))
        self.assertTrue(settings.background)
        self.assertFalse(settings.mouse_takeover)
        abort = AbortController(settings.mouse_takeover)
        abort.handle_move(500, 500)
        abort.handle_move(50, 50)
        abort.handle_click(123, 123)
        abort.check()
        target = BackgroundTarget(abort, "jpeg", 400, 300)
        instructions = build_instructions(settings, target, "native")
        self.assertIn("TextEdit", instructions)
        self.assertNotIn("primary monitor", instructions)
        self.assertNotIn("Spotlight", instructions)
        abort.abort("Stop button")
        with self.assertRaises(AbortedError):
            target.wait(1)

    def test_no_desktop_fallback_on_launch_failure(self):
        with patch("skydive.Settings.from_env", return_value=Settings()), patch(
            "skydive._background_target", side_effect=DirectError("no target")
        ), patch("input_mac.MacInput") as mac, patch(
            "screen.ScreenCapture"
        ) as display, redirect_stderr(io.StringIO()):
            self.assertEqual(skydive.main(["--background", "click Start"]), 1)
            self.assertEqual(skydive.main(["--background-app", "  ", "click Start"]), 2)
            self.assertEqual(skydive.main(["--background", "--mode", "guide"]), 2)
        mac.assert_not_called()
        display.assert_not_called()

    def test_background_cli_uses_private_input_capture_and_cleanup(self):
        target = BackgroundTarget(AbortController(False), "png", 600, 400)
        target.type_text = Mock()
        target._grab = Mock(return_value=Image.new("RGB", (600, 400)))
        target.close = Mock()
        with tempfile.TemporaryDirectory() as folder, patch(
            "skydive.Settings.from_env", return_value=Settings()
        ), patch("skydive._background_target", return_value=target), patch(
            "safety.AbortController.start"
        ), patch("input_mac.MacInput") as mac, patch("screen.ScreenCapture") as display, patch(
            "mac_apps.foreground_identity"
        ) as front, patch("builtins.input", return_value="yes"), redirect_stdout(io.StringIO()):
            path = Path(folder, "result.png")
            rc = skydive.main(["--background", "--snapshot", str(path), 'type "abc"'])
            self.assertEqual(rc, 0)
            with Image.open(path) as image:
                self.assertEqual(image.size, (600, 400))
        target.close.assert_called_once()
        target.type_text.assert_called_once_with("abc")
        mac.assert_not_called()
        display.assert_not_called()
        front.assert_not_called()

    def test_no_native_launch_or_annotations(self):
        target = BackgroundTarget(AbortController(False), "jpeg", 400, 300)
        executor = Executor(target, SafetyGate(mode="legacy"))
        with patch("mac_apps.open_app") as launch, patch("mac_apps.open_url") as navigate, patch(
            "input_mac.current_position"
        ) as cursor:
            for action in ("open", "open_url", "note", "clear"):
                with self.assertRaises(SafetyBlockedError):
                    executor.perform({"type": action, "text": "example"})
        launch.assert_not_called()
        navigate.assert_not_called()
        cursor.assert_not_called()

    def test_failed_model_click_stops_the_batch(self):
        target = BackgroundTarget(AbortController(False), "jpeg", 400, 300)
        target.click = Mock(side_effect=DirectError("missing field"))
        gate = SafetyGate(mode="legacy")
        with self.assertRaisesRegex(SafetyBlockedError, "missing field"):
            Executor(target, gate).perform({"type": "click", "x": 50, "y": 60})

    def test_direct_url_review_can_decline_before_navigation(self):
        task = "open https://example.test"
        self.assertIsNone(commands.parse(task))
        target = BackgroundTarget(AbortController(False), "jpeg", 400, 300)
        target.open_url = Mock()
        approve = Mock(return_value=False)
        gate = SafetyGate(mode="review", approver=approve)
        with self.assertRaises(DeclinedError):
            try_direct(task, capture=target, executor=Executor(target, gate))
        self.assertIn("https://example.test", approve.call_args.args[0])
        target.open_url.assert_not_called()

    def test_preview_does_not_annotate_original(self):
        overlay = Overlay(enabled=False)
        overlay._send = Mock()
        image = Image.new("RGB", (800, 600), "white")
        overlay.preview(image, (400, 300))
        self.assertEqual(image.getpixel((400, 300)), (255, 255, 255))
        self.assertEqual(overlay._send.call_args.args[0]["type"], "preview")


class NativeWindowTests(unittest.TestCase):
    def setUp(self):
        self.target = BackgroundWindow.__new__(BackgroundWindow)
        BackgroundTarget.__init__(self.target, AbortController(False), "png", 600, 400)
        self.target.name = "Sample"
        self.target.pid = 123
        self.target.window_id = 9
        self.target.app = "owner"
        self.target.window = "original"
        self.target.bounds = (50, 30, 600, 400)
        self.target.editor = None

    def test_restricted_target(self):
        with self.assertRaises(SafetyBlockedError):
            BackgroundWindow(AbortController(False), "Terminal")

    def test_foreground_takeover_blocks_edit(self):
        with patch("background_mac.AppKit") as kit, patch("background_mac._set") as write:
            front = kit.NSWorkspace.sharedWorkspace.return_value.frontmostApplication.return_value
            front.processIdentifier.return_value = 123
            with self.assertRaises(SafetyBlockedError):
                self.target.type_text("do not type")
            write.assert_not_called()

    def test_refuse_replacement_window_capture(self):
        with patch.object(self.target, "_check"), patch("background_mac._window") as window, patch(
            "background_mac._capture"
        ) as capture:
            window.return_value.windowID.return_value = 10
            with self.assertRaises(SafetyBlockedError):
                self.target.grab()
            capture.assert_not_called()

    def test_targeted_text_and_stale_field(self):
        attributes = {"AXRole": "AXTextField", "AXWindow": "original"}
        with patch.object(self.target, "_check"), patch("background_mac.AX") as ax, patch(
            "background_mac._attr", side_effect=lambda element, key: attributes.get(key)
        ):
            ax.AXUIElementCopyElementAtPosition.return_value = (0, "field")
            ax.AXUIElementIsAttributeSettable.return_value = (0, True)
            ax.AXUIElementSetAttributeValue.return_value = 0
            self.target.click(10, 20)
            ax.AXUIElementCopyElementAtPosition.assert_called_once_with("owner", 60, 50, None)
            self.target.type_text("hello")
            ax.AXUIElementSetAttributeValue.assert_called_once_with("field", "AXSelectedText", "hello")
            attributes["AXWindow"] = "unrelated"
            with self.assertRaises(DirectError):
                self.target.type_text("wrong")
            with self.assertRaises(DirectError):
                self.target.click(10, 20)
            self.assertEqual(ax.AXUIElementSetAttributeValue.call_count, 1)

    def test_press_button_without_system_mouse(self):
        with patch.object(self.target, "_check"), patch("background_mac.AX") as ax, patch(
            "background_mac._attr", side_effect=["original", "AXButton"]
        ):
            ax.AXUIElementCopyElementAtPosition.return_value = (0, "button")
            ax.AXUIElementCopyActionNames.return_value = (0, ["AXPress"])
            ax.AXUIElementPerformAction.return_value = 0
            self.target.click(15, 35)
            ax.AXUIElementPerformAction.assert_called_once_with("button", "AXPress")
            self.assertEqual(self.target.position, (15, 35))


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.abort = AbortController(False)
        try:
            cls.browser = BackgroundBrowser(cls.abort, "png")
        except Exception as exc:
            if isinstance(exc, ImportError) or "Executable doesn't exist" in str(exc):
                raise unittest.SkipTest("Install Playwright Chromium for browser tests") from exc
            raise
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.abort.reset()
        self.browser.address = None
        self.page = self.browser.page
        self.page.set_content('<body style="height:2000px"><input style="width:300px;height:50px">')

    def test_pointer_keyboard_scroll_and_capture(self):
        b = self.browser
        b.click(20, 20)
        b.type_text("First")
        b.keypress(["CMD", "A"])
        b.type_text("Sky ✈")
        self.assertEqual(self.page.locator("input").input_value(), "Sky ✈")
        b.drag([(35, 90), (105, 110)], keys=["SHIFT"])
        self.assertEqual(b.position, (105, 110))
        b.scroll(100, 200, 0, 420)
        self.page.wait_for_function("window.scrollY > 0")
        self.assertEqual(b.position, (100, 200))
        shot = b.screenshot()
        self.assertEqual((shot.width, shot.height), (1280, 800))
        self.assertTrue(shot.image_url.startswith("data:image/png;base64,"))

    def test_address_bar_navigation_without_network(self):
        b = self.browser
        self.page.route(
            "https://example.test/**",
            lambda route: route.fulfill(
                status=200, content_type="text/html", body="<title>Local fixture</title>"
            ),
        )
        b.keypress(["CMD", "L"])
        b.type_text("https://example.test/")
        self.assertEqual(b.grab().getpixel((0, 0)), (24, 37, 52))
        b.keypress(["RETURN"])
        self.assertEqual(self.page.title(), "Local fixture")
        self.assertIsNone(b.address)

    def test_location_field_does_not_click_through_to_page(self):
        self.browser.keypress(["CMD", "L"])
        self.browser.click(20, 20)
        self.assertEqual(self.browser.address, "")
        self.assertFalse(self.page.locator("input:focus").count())

    def test_browser_ui_only_skips_pixels_and_field_values(self):
        from ui_state import Observer

        self.page.set_content("""
            <input aria-label="Name" value="private-content">
            <input type="password" aria-label="secret">
            <button onclick="this.innerText='Finished'">Start</button>
            <button hidden>Invisible</button>
        """)
        gate = SafetyGate()
        observer = Observer(self.browser, "ui", gate, self.abort)
        with patch.object(self.page, "screenshot", side_effect=AssertionError("captured")), patch(
            "direct.recognize_vision", side_effect=AssertionError("used OCR")
        ):
            context = observer.screenshot().context
            self.assertIn("Name", context)
            for hidden in ("secret", "private-content", "Invisible"):
                self.assertNotIn(hidden, context)
            try_direct("click Start", capture=observer, executor=Executor(self.browser, gate))
            self.assertIn("Finished", observer.screenshot().context)

    def test_invalid_urls_clipboard_and_cancellation(self):
        for url in ("file:///tmp/test", "javascript:alert(1)", "https://"):
            with self.assertRaises(DirectError):
                self.browser.open_url(url)
        with self.assertRaises(DirectError):
            self.browser.keypress(["CMD", "V"])
        self.abort.abort("stop")
        with self.assertRaises(AbortedError):
            self.browser.click(10, 20)
