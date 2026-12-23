"""Prompt pipeline: weekly meter, custom instructions, input priority, guard status."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import config
import skydive
from config import Settings, compose_instructions
from executor import Executor
from instructions_store import InstructionsStore
from live_agent import LivePrewarm
from safety import AbortedError, AbortController, SafetyGate
from usage import Usage, UsageMeter, _current_week


class UsageMeterTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.path = Path(self.root.name) / "state" / "usage_meter.json"

    def test_prompt_meter_persists_shared_week_and_counts(self):
        meter = UsageMeter(self.path, weekly_token_budget=1000)
        meter.begin_prompt("balanced")
        stats = Usage()
        stats.requests = 2
        stats.images = 1
        stats.image_bytes = 2048
        stats.reported_tokens = 250
        stats.audio_samples = 16000
        meter.add(stats)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        again = UsageMeter(self.path, weekly_token_budget=1000)
        summary = again.summary()
        self.assertIn("1 prompt(s)", summary)
        self.assertIn("2 model requests", summary)
        self.assertIn("1 images", summary)
        self.assertIn("1.0s mic", summary)
        self.assertIn("250/1,000 tokens (25%)", summary)
        self.assertEqual(again.command("/usage"), summary)
        self.assertIsNone(again.command("/other"))

    def test_old_week_resets_and_speed_is_counted(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps({"week": "1999-W01", "prompts": 99, "requests": 50}), encoding="utf-8"
        )
        meter = UsageMeter(self.path)
        self.assertIn("0 prompt(s)", meter.summary())
        meter.begin_prompt("fastest")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["week"], _current_week())
        self.assertEqual(data["prompts"], 1)
        self.assertEqual(data["speeds"]["fastest"], 1)
        self.assertEqual(data["last_speed"], "fastest")


class InstructionsTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.env = patch.dict(os.environ, {"SKYDIVE_STATE_DIR": self.root.name}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = Path(self.root.name) / "instructions.md"
        self.store = InstructionsStore(self.path)

    def test_save_reload_clear_and_owner_only_file(self):
        self.assertIn("No custom instructions", self.store.command("/instructions"))
        reply = self.store.command("/instructions Save exports to ~/Desktop/Reports")
        self.assertIn("saved", reply)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.load(), "Save exports to ~/Desktop/Reports")
        self.assertIn("Save exports", self.store.command("/instructions"))
        self.assertIn("cleared", self.store.command("/instructions clear"))
        self.assertFalse(self.path.exists())
        self.assertIn("No custom instructions", self.store.command("/instructions"))
        self.assertIn("limit", self.store.command("/instructions " + "x" * 5000))

    def test_config_merges_env_and_file_and_rebuilds_settings(self):
        self.path.write_text("Keep answers short\n", encoding="utf-8")
        with patch.dict(
            os.environ,
            {"SKYDIVE_STATE_DIR": self.root.name, "SKYDIVE_INSTRUCTIONS": "Use British spelling"},
            clear=False,
        ):
            settings = Settings.from_env()
        self.assertEqual(
            settings.instructions, "Use British spelling\nKeep answers short"
        )
        self.assertEqual(settings.env_instructions, "Use British spelling")
        settings.instructions = compose_instructions(settings.env_instructions, "New rule")
        self.assertEqual(settings.instructions, "Use British spelling\nNew rule")
        self.store.command("/instructions Fresh custom rule")
        self.store.rebuild(settings)
        self.assertEqual(settings.instructions, "Use British spelling\nFresh custom rule")

    def test_cli_instructions_append_to_existing_file(self):
        self.path.write_text("File rule", encoding="utf-8")
        with patch.dict(
            os.environ,
            {"SKYDIVE_STATE_DIR": self.root.name, "SKYDIVE_INSTRUCTIONS": "Env rule"},
            clear=False,
        ):
            settings = Settings.from_env()
            skydive.apply_cli(settings, skydive.parse_args(["--instructions", "CLI rule"]))
        self.assertEqual(
            settings.instructions, "Env rule\nCLI rule\nFile rule"
        )


class InputPriorityAndSafetyTests(unittest.TestCase):
    def test_physical_input_marks_user_active_and_synthetic_is_ignored(self):
        import input_mac

        controller = AbortController(mouse_takeover=False)
        before = controller._last_human
        controller.handle_move(10, 20, injected=True)
        self.assertEqual(controller._last_human, before)
        old = input_mac.LAST_SYNTHETIC
        try:
            input_mac.LAST_SYNTHETIC = time.monotonic() - 10.0
            controller.handle_move(12, 24)
        finally:
            input_mac.LAST_SYNTHETIC = old
        self.assertTrue(controller.human_active(1.0))
        controller._last_human = time.monotonic() - 2.0
        self.assertFalse(controller.human_active(0.2))
        controller.yield_to_user(window=0.2, timeout=0.3)  # returns immediately

    def test_yield_pauses_while_user_keeps_using_hardware(self):
        controller = AbortController()
        controller.can_pause = True
        controller._last_human = time.monotonic()
        with self.assertRaises(AbortedError):
            controller.yield_to_user(window=5.0, timeout=0.05)
        self.assertTrue(controller.paused)
        self.assertIn("user actively using", controller.reason)

    def test_executor_yields_before_input_but_not_markers(self):
        inp = Mock(background=False)
        yield_mock = Mock()
        ex = Executor(
            inp,
            SafetyGate(mode="auto"),
            yield_to_user=yield_mock,
        )
        ex.perform({"type": "click", "x": 10, "y": 20})
        self.assertEqual(yield_mock.call_count, 1)
        ex.perform({"type": "note", "text": "hello"})
        ex.perform({"type": "wait", "seconds": 0})
        self.assertEqual(yield_mock.call_count, 1)

    def test_safety_review_shows_checking_status(self):
        seen = []
        gate = SafetyGate(
            mode="review",
            approver=lambda detail: seen.append(detail) or True,
        )
        out = io.StringIO()
        with redirect_stdout(out):
            gate.review({"type": "click", "x": 5, "y": 6})
        self.assertIn("Checking this action for safety", out.getvalue())
        self.assertIn("click x=5 y=6", seen[0])


class LivePipelineTests(unittest.TestCase):
    def test_live_prewarm_connects_once_and_returns_ready_socket(self):
        socket = Mock()
        socket.recv.return_value = '{"setupComplete":{}}'
        settings = Settings(live=True, gemini_api_key="fixture")
        capture = SimpleNamespace(
            point_width=100, point_height=80, native_width=100, native_height=80
        )
        with patch("live_agent.connect", return_value=socket) as connect:
            prewarm = LivePrewarm(settings, capture, ttl=30.0)
            prewarm.start()
            deadline = time.monotonic() + 2.0
            warm = None
            while time.monotonic() < deadline and warm is None:
                warm = prewarm.acquire()
                if warm is None:
                    time.sleep(0.01)
            self.assertIs(warm, socket)
            self.assertIsNone(prewarm.acquire())
            connect.assert_called_once()
            setup = json.loads(socket.send.call_args.args[0])
            self.assertIn("setup", setup)
            prewarm.stop()

    def test_live_prewarm_ttl_discards_stale_socket(self):
        socket = Mock()
        socket.recv.return_value = '{"setupComplete":{}}'
        settings = Settings(live=True, gemini_api_key="fixture")
        capture = SimpleNamespace(
            point_width=100, point_height=80, native_width=100, native_height=80
        )
        with patch("live_agent.connect", return_value=socket):
            prewarm = LivePrewarm(settings, capture, ttl=0.01)
            prewarm.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and prewarm._ready is None:
                time.sleep(0.01)
            time.sleep(0.02)
            self.assertIsNone(prewarm.acquire())
            socket.close.assert_called()
            prewarm.stop()

    def test_live_fps_config_and_cli(self):
        with patch.dict(os.environ, {"SKYDIVE_FPS": "10"}, clear=False):
            self.assertEqual(Settings.from_env().live_fps, 10.0)
        settings = Settings()
        skydive.apply_cli(settings, skydive.parse_args(["--fps", "60"]))
        self.assertEqual(settings.live_fps, 60.0)
        skydive.apply_cli(settings, skydive.parse_args(["--fps", "0.01"]))
        self.assertEqual(settings.live_fps, 0.2)


if __name__ == "__main__":
    unittest.main()
