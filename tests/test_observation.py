"""Control discovery, display transforms, private pasteboard and local Live protocol tests."""

import base64
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString
from PIL import Image
from websockets.sync.server import serve

import agent
import gemini_agent
import skydive
import typing_mac
from anthropic_agent import AnthropicAgent
from config import Settings
from direct import try_direct
from displays import Display, Layout
from executor import Executor
from input_mac import MacInput
from live_agent import LiveAgent
from safety import AbortController, SafetyBlockedError, SafetyGate
from screen import ImageCapture, ScreenCapture, Screenshot
from ui_state import Observer, Control


class DisplayTests(unittest.TestCase):
    def setUp(self):
        self.displays = [Display(3, 0, 0, 60, 40), Display(7, -40, -10, 40, 40)]
        fake = patch("displays.connected", return_value=self.displays)
        self.connected = fake.start()
        self.addCleanup(fake.stop)

    def test_mixed_resolution_canvas_and_clicks(self):
        capture = ScreenCapture(display="all")
        self.assertEqual(capture.layout.bounds, (-40, -10, 100, 50))

        def raw(bounds):
            scale = 2 if bounds["left"] == 0 else 1
            w, h = scale * bounds["width"], scale * bounds["height"]
            color = (0, 0, 255, 0) if scale == 2 else (255, 0, 0, 0)
            return SimpleNamespace(width=w, height=h, bgra=bytes(color) * (w * h))

        capture._sct = Mock(grab=raw)
        image = capture.grab()
        self.assertEqual(image.size, (100, 50))
        self.assertEqual(image.getpixel((39, 5)), (0, 0, 255))
        self.assertEqual(image.getpixel((40, 10)), (255, 0, 0))
        self.assertEqual(image.getpixel((58, 4)), (0, 0, 0))
        inp = Mock(background=False)
        executor = Executor(inp, SafetyGate(), layout=capture.layout, point_width=100, point_height=50)
        executor.perform({"type": "click", "x": 15, "y": 6})
        inp.click.assert_called_once_with(-25, -4, button="left", count=1, keys=[])
        executor.perform({"type": "drag", "path": [{"x": 20, "y": 16}, {"x": 60, "y": 25}]})
        inp.drag.assert_called_once_with([(-20, 6), (20, 15)], keys=[])
        with self.assertRaises(SafetyBlockedError):
            executor.perform({"type": "click", "x": 70, "y": 5})
        self.assertEqual(inp.click.call_count, 1)

    def test_single_external_and_rearrange(self):
        layout = Layout("2")
        self.assertEqual(layout.global_point(0, 0), (-40, -10))
        self.assertEqual(layout.global_point(30, 25), (-10, 15))
        self.connected.return_value = self.displays[:1]
        with self.assertRaises(SafetyBlockedError):
            layout.check()


class TypingTests(unittest.TestCase):
    def setUp(self):
        self.board = NSPasteboard.pasteboardWithUniqueName()
        self.addCleanup(self.board.releaseGlobally)
        pasteboard = patch.object(typing_mac, "NSPasteboard")
        pasteboard.start().generalPasteboard.return_value = self.board
        self.addCleanup(pasteboard.stop)

    def test_restore_multiple_items_and_formats_on_failure(self):
        items = []
        for types in (
            {"public.png": b"image-data", "public.utf8-plain-text": b"caption"},
            {"public.html": b"<b>hello</b>"},
        ):
            item = NSPasteboardItem.alloc().init()
            for kind, data in types.items():
                self.assertTrue(item.setData_forType_(data, kind))
            items.append(item)
        self.assertTrue(self.board.writeObjects_(items))

        def snapshot():
            return [
                {k: bytes(item.dataForType_(k)) for k in item.types()}
                for item in self.board.pasteboardItems()
            ]

        before = snapshot()

        def paste():
            self.assertEqual(self.board.stringForType_(NSPasteboardTypeString), "Skydive")
            raise RuntimeError("interrupted")

        with self.assertRaises(RuntimeError):
            typing_mac.paste_preserving_items("Skydive", paste)
        self.assertEqual(snapshot(), before)

    def test_preserve_concurrent_copy_and_empty_board(self):
        typing_mac.paste_preserving_items("temp", lambda: None)
        self.assertFalse(self.board.pasteboardItems())

        def copy():
            self.board.clearContents()
            self.board.setString_forType_("new copy", NSPasteboardTypeString)

        typing_mac.paste_preserving_items("temp", copy)
        self.assertEqual(self.board.stringForType_(NSPasteboardTypeString), "new copy")

    def test_accessibility_preferred_and_no_double_insert(self):
        inp = MacInput(type_mode="auto")
        inp._type_via_clipboard = Mock()
        with patch.object(typing_mac, "AX") as ax:
            ax.AXIsProcessTrusted.return_value = True
            ax.AXUIElementCopyAttributeValue.side_effect = lambda _, key, out: (
                0,
                "field" if key == "AXFocusedUIElement" else None,
            )
            ax.AXUIElementIsAttributeSettable.return_value = (0, True)
            ax.AXUIElementSetAttributeValue.return_value = 0
            inp.type_text("café ✈")
            ax.AXUIElementSetAttributeValue.assert_called_once_with("field", "AXSelectedText", "café ✈")
            ax.AXUIElementSetAttributeValue.return_value = -1
            with self.assertRaises(SafetyBlockedError):
                inp.type_text("once")
        inp._type_via_clipboard.assert_not_called()

    def test_unicode_keeps_scalar_boundaries(self):
        inp = MacInput(type_mode="unicode", type_delay=0)
        inp._post_unicode = Mock()
        inp.type_text("a😀b")
        self.assertEqual([call.args[0] for call in inp._post_unicode.call_args_list], ["a", "😀", "b"])


class ObservationTests(unittest.TestCase):
    def test_provider_payloads_without_images(self):
        shot = Screenshot("", 200, 200, 0, "visible-controls")
        settings = Settings(observe="ui")
        self.assertEqual(skydive.resolve_mode(settings), "vision")
        self.assertEqual(agent._observation(shot), [{"type": "input_text", "text": shot.context}])
        self.assertEqual(AnthropicAgent._observation(shot), [{"type": "text", "text": shot.context}])
        for payload in (
            gemini_agent.build_request_body(settings, "task", [], shot, "system"),
            gemini_agent.build_plan_body(settings, "task", shot, "system"),
            gemini_agent.build_verify_body(settings, "task", [], [], shot, "system"),
        ):
            self.assertIn(shot.context, json.dumps(payload))
            self.assertNotIn("inlineData", json.dumps(payload))

    def test_ui_discovery_and_delta_without_screenshots_or_ocr(self):
        source = SimpleNamespace(point_width=300, point_height=180, grab=Mock(), screenshot=Mock())
        observer = Observer(source, "ui", SafetyGate(), AbortController(False))
        observer.controls = Mock(return_value=[Control("Button", "Start", (20, 10, 60, 40))])
        shot = observer.screenshot()
        self.assertIn("Start", shot.context)
        self.assertFalse(shot.image_url)
        inp = Mock(background=False)
        with patch("direct.recognize_vision") as ocr:
            try_direct("click Start", capture=observer, executor=Executor(inp, SafetyGate()))
            ocr.assert_not_called()
        inp.click.assert_called_once_with(50, 30, button="left", count=1, keys=[])
        observer.controls.return_value = [Control("Button", "Finish", (20, 10, 60, 40))]
        self.assertIn("+1 -1", observer.screenshot().context)
        source.grab.assert_not_called()
        source.screenshot.assert_not_called()

    def test_restricted_before_observation(self):
        source = Mock()
        observer = Observer(
            source, "hybrid", SafetyGate(app_guard=lambda: ("Terminal", "")), AbortController(False)
        )
        with self.assertRaises(SafetyBlockedError):
            observer.screenshot()
        source.screenshot.assert_not_called()

    def test_live_selects_gemini_only_on_request(self):
        settings = Settings()
        skydive.apply_cli(settings, skydive.parse_args(["--live", "--background"]))
        self.assertEqual(settings.provider, "gemini")
        self.assertFalse(settings.direct)
        self.assertFalse(settings.live_mic)
        self.assertEqual(skydive.main(["--live-mic"]), 2)
        self.assertEqual(skydive.main(["--live", "--observe", "ui"]), 2)


class TestFrames(ImageCapture):
    point_width = 160
    point_height = 90

    def grab(self, mode="native"):
        return Image.new("RGB", (160, 90), "white")


class LiveTests(unittest.TestCase):
    def test_microphone_chunks_without_recording_audio(self):
        abort = AbortController(False)
        capture = Observer(TestFrames(), "screen", SafetyGate(), abort)
        runner = LiveAgent(Settings(live=True, live_mic=True, observe="screen"), capture, Mock(), abort)
        socket = MagicMock()
        socket.recv.return_value = '{"setupComplete":{}}'
        sent = threading.Event()
        finished = threading.Event()
        fake_audio = b"\x05\x00" * 1600
        chunks = []

        def packets():
            if sent.wait(timeout=2):
                yield json.dumps(
                    {"serverContent": {"turnComplete": True, "outputTranscription": {"text": "OK"}}}
                )
            finished.wait(timeout=2)

        socket.__iter__.side_effect = packets
        with patch("sounddevice.RawInputStream") as stream:

            def record(payload):
                packet = json.loads(payload).get("realtimeInput", {})
                if "text" in packet:
                    stream.call_args.kwargs["callback"](fake_audio, 1600, None, None)
                if "audio" in packet:
                    chunks.append(packet["audio"])
                    sent.set()

            socket.send.side_effect = record
            try:
                self.assertEqual(runner._session(socket, "test fixture"), "OK")
            finally:
                finished.set()
            stream.return_value.__exit__.assert_called_once()
        self.assertEqual(chunks[0]["mimeType"], "audio/pcm;rate=16000")
        self.assertEqual(base64.b64decode(chunks[0]["data"]), fake_audio)

    def test_loopback_frames_tool_and_confirmation(self):
        packets = []

        def peer(ws):
            def read():
                msg = json.loads(ws.recv(timeout=6))
                packets.append(msg)
                return msg

            read()
            ws.send(json.dumps({"setupComplete": {}}))
            read()
            read()
            read()
            ws.send(
                json.dumps(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "action1",
                                    "name": "computer",
                                    "args": {"action": "click", "x": 50, "y": 45},
                                }
                            ]
                        }
                    }
                )
            )
            read()
            read()
            ws.send(
                json.dumps(
                    {"serverContent": {"turnComplete": True, "outputTranscription": {"text": "Done"}}}
                )
            )
            for _ in ws:
                pass

        abort = AbortController(False)
        approvals = Mock(return_value=True)
        gate = SafetyGate(mode="review", approver=approvals)
        settings = Settings(
            live=True, observe="screen", gemini_api_key="fixture", gemini_model="gemini-live-1"
        )
        source = Observer(TestFrames(), "screen", gate, abort)
        inp = Mock(background=False)
        agent = LiveAgent(settings, source, Executor(inp, gate), abort)
        with serve(peer, "127.0.0.1", 0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch("live_agent.ENDPOINT", f"ws://127.0.0.1:{server.socket.getsockname()[1]}/"):
                    self.assertEqual(agent.run("Click the target"), "Done")
            finally:
                server.shutdown()
                thread.join(2)
        self.assertIn("setup", packets[0])
        self.assertIn("text", packets[2]["realtimeInput"])
        for i in (1, 3, 4):
            self.assertIn("video", packets[i]["realtimeInput"])
        self.assertEqual(packets[5]["toolResponse"]["functionResponses"][0]["id"], "action1")
        approvals.assert_called_once()
        inp.click.assert_called_once_with(50, 45, button="left", count=1, keys=[])
