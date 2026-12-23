"""Local cost controls, without network requests or real desktop input."""

import io
import json
import threading
import unittest
from array import array
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from PIL import Image, ImageDraw

from anthropic_agent import AnthropicAgent
from config import Settings
from errors import AgentError
from executor import Executor
from live_agent import LiveAgent
from media_budget import FrameFilter, AudioGate
from safety import AbortController, SafetyGate
from screen import ImageCapture
from ui_state import Observer, Control, verification_shot
from usage import measure, request


class Fixture(ImageCapture):
    point_width = 1280
    point_height = 800

    def __init__(self):
        super().__init__()
        self.step = 0
        self.grabs = 0

    def grab(self, mode="points"):
        self.grabs += 1
        frame = Image.new("RGB", (1280, 800), "white")
        ImageDraw.Draw(frame).text((20, 20), f"Step {self.step}", fill="black")
        return frame

    def click(self, x, y, **kwargs):
        self.step += 1


def fixture(economy=True):
    gate = SafetyGate(mode="review", approver=lambda _: True)
    cap = Observer(Fixture(), "hybrid", gate, AbortController(False))
    cap.controls = lambda: [Control("button", f"Step {cap.step}", (10, 10, 80, 40))]
    cap.begin_task("Advance ten steps", economy=economy)
    return cap


def scripted_run(economy=True):
    cap = fixture(economy)

    def text(value):
        return SimpleNamespace(content=[{"type": "text", "text": value}])

    replies = [
        text(json.dumps({"mode": "act", "answer": "", "milestones": ["Click ten times", "Verify"]}))
    ]
    for i in range(10):
        replies.append(
            SimpleNamespace(
                content=[
                    {
                        "type": "tool_use",
                        "id": str(i),
                        "name": "computer",
                        "input": {"action": "click", "x": 50, "y": 30},
                    }
                ]
            )
        )
    replies.extend(
        [text("Done"), text(json.dumps({"complete": True, "missing": [], "summary": "Verified"}))]
    )
    create = Mock(side_effect=replies)
    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    settings = Settings(economy=economy, settle_seconds=0)
    runner = AnthropicAgent(
        client, settings, cap, Executor(cap.source, cap.safety), cap.safety, cap.abort
    )
    with redirect_stdout(io.StringIO()), measure() as stats:
        result = runner.run("Advance ten steps")
    return stats, create.call_args_list, cap, result


class EconomyTests(unittest.TestCase):
    def test_request_history_keeps_tool_pairs_and_only_current_view(self):
        stats, calls, cap, result = scripted_run(False)
        self.assertEqual((result, cap.step), ("Done", 10))
        self.assertEqual((stats.requests, stats.images), (13, 13))
        messages = calls[-2].kwargs["messages"]
        self.assertEqual(len(messages), 21)
        for i in range(10):
            self.assertEqual(messages[1 + 2 * i]["content"][0]["id"], str(i))
            self.assertEqual(messages[2 + 2 * i]["content"][0]["tool_use_id"], str(i))
        self.assertNotIn("Step 0", json.dumps(messages))
        self.assertIn("Step 10", json.dumps(messages))

    def test_economy_refresh_and_independent_verification(self):
        stats, calls, cap, result = scripted_run()
        self.assertEqual((result, cap.step), ("Done", 10))
        self.assertEqual((stats.requests, stats.images, cap.grabs), (13, 2, 2))
        self.assertEqual(calls[-1].kwargs["messages"][0]["content"][0]["type"], "image")

    def test_explicit_visual_stall_missing_and_task_reset(self):
        cap = fixture()
        self.assertFalse(cap.screenshot().image_url)
        self.assertTrue(cap.screenshot().image_url)
        cap.source.step += 1
        Executor(cap.source, cap.safety, request_image=cap.request_image).perform(
            {"type": "screenshot"}
        )
        self.assertTrue(cap.screenshot().image_url)
        cap.begin_task("Describe the chart", economy=True)
        self.assertTrue(cap.screenshot().image_url)
        cap.begin_task("Click next", economy=True)
        self.assertFalse(cap.screenshot().image_url)
        cap.controls = lambda: []
        self.assertTrue(cap.screenshot().image_url)

    def test_no_pixels_in_ui_mode_even_for_verification(self):
        cap = fixture()
        cap.observe_mode = "ui"
        cap.begin_task("Describe this image", economy=True)
        cap.request_image()
        shot = verification_shot(cap, cap.screenshot())
        self.assertFalse(shot.image_url)
        self.assertEqual(cap.grabs, 0)

    def test_budget_checks_all_blocks_before_dispatch(self):
        image = {"type": "input_image", "image_url": "data:image/jpeg;base64,ABCD"}
        call = Mock(return_value={"usage": {"total_tokens": 12}})
        with measure(2) as stats:
            request({"input": [{"content": [image]}]}, call)
            request({"input": [{"output": dict(image, type="computer_screenshot")}]}, call)
            with self.assertRaises(AgentError):
                request({"contents": [{"parts": [{"inlineData": {"data": "QUJD"}}]}]}, call)
            self.assertEqual((call.call_count, stats.images, stats.reported_tokens), (2, 2, 24))
        with measure(0) as stats:
            request(
                {"messages": [{"content": [{"type": "text", "text": "OK"}]}]},
                lambda: {"usageMetadata": {"totalTokenCount": 17}},
            )
            self.assertEqual((stats.images, stats.reported_tokens), (0, 17))

    def test_frame_filter_and_heartbeat(self):
        policy = FrameFilter()
        image = Image.new("RGB", (100, 100), "white")
        self.assertEqual(sum(policy.accept(image, second) for second in range(60)), 4)
        changed = image.copy()
        changed.putpixel((37, 45), (255, 255, 254))
        self.assertTrue(policy.accept(changed, 60 - 0.1))
        self.assertTrue(policy.accept(changed, 61, force=True))
        self.assertFalse(policy.accept(changed, 62))

    def test_silence_pre_roll_tail_and_reset(self):
        gate = AudioGate()
        quiet = bytes(3200)
        speech = array("h", [1200] * 1600).tobytes()
        for _ in range(30):
            self.assertEqual(gate.feed(quiet), ([], False))
        self.assertEqual(gate.feed(speech), ([quiet, quiet, speech], False))
        for _ in range(4):
            self.assertEqual(gate.feed(quiet), ([quiet], False))
        self.assertEqual(gate.feed(quiet), ([quiet], True))
        self.assertEqual(gate.feed(quiet), ([], False))
        gate.reset()
        self.assertEqual(gate.feed(speech), ([speech], False))
        self.assertTrue(gate.reset())

    def test_live_budget_rejects_video_before_socket_send(self):
        cap = fixture()
        runner = LiveAgent(Settings(live=True, economy=True), cap, Mock(), cap.abort)
        socket = MagicMock()
        socket.recv.return_value = '{"setupComplete":{}}'
        stop = threading.Event()

        def packets():
            stop.wait(2)
            return iter(())

        socket.__iter__.side_effect = packets
        try:
            with measure(0), self.assertRaisesRegex(AgentError, "Image budget"):
                runner._session(socket, "test")
        finally:
            stop.set()
        socket.send.assert_called_once()
        self.assertIn("setup", json.loads(socket.send.call_args.args[0]))

    def test_idle_live_does_not_encode_duplicate(self):
        cap = fixture()
        cap.source.encode = Mock(wraps=cap.source.encode)
        settings = Settings(live=True, economy=True)
        runner = LiveAgent(settings, cap, Executor(cap.source, cap.safety), cap.abort)
        socket = MagicMock()
        socket.recv.return_value = '{"setupComplete":{}}'
        ready = threading.Event()
        stop = threading.Event()

        def packets():
            if ready.wait(3):
                yield json.dumps(
                    {"serverContent": {"turnComplete": True, "outputTranscription": {"text": "OK"}}}
                )
            stop.wait(3)

        socket.__iter__.side_effect = packets
        original = cap.grab

        def grab(mode):
            result = original(mode)
            if cap.grabs == 2:
                ready.set()
            return result

        with patch.object(cap, "grab", side_effect=grab), measure() as stats:
            try:
                self.assertEqual(runner._session(socket, "wait"), "OK")
            finally:
                stop.set()
            self.assertEqual((stats.images, stats.skipped_frames), (1, 1))
            self.assertEqual(cap.source.encode.call_count, 1)
