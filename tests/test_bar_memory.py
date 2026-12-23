"""Offline coverage of command-bar memory, prompt boundaries and local references."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import skydive
from bar_memory import BarMemory, context_prefix, note_path
from config import Settings, build_instructions
from direct import try_direct
from errors import LabelError
from executor import Executor
from labels import Target
from safety import SafetyGate
from workflow import build_action_prompt, build_plan_prompt, build_verify_prompt


class BarMemoryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name, "memory", "desktop.json")
        self.memory = BarMemory(self.path)

    def test_default_opt_out_and_target_scopes(self):
        self.assertTrue(Settings().memory)
        with patch.dict(os.environ, {"SKYDIVE_MEMORY": "off"}, clear=True):
            config = Settings.from_env()
            self.assertFalse(config.memory)
            skydive.apply_cli(config, skydive.parse_args(["--memory", "--bar"]))
            self.assertTrue(config.memory)
            skydive.apply_cli(config, skydive.parse_args(["--no-memory"]))
            self.assertFalse(config.memory)
        paths = {
            note_path(Settings(background=bg, background_app=name))
            for bg, name in [
                (False, ""),
                (True, ""),
                (True, "Notes"),
                (True, "TextEdit"),
            ]
        }
        self.assertEqual(len(paths), 4)

    def test_transient_turns_saved_preferences_and_reset(self):
        self.memory.record("Draw a chart", "Chart in Budget")
        self.assertFalse(self.path.exists())
        self.memory.command("/remember Use short headings")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("Budget", self.path.read_text())
        restarted = BarMemory(self.path)
        self.assertEqual(restarted.command("/memory 1"), "Use short headings")
        self.assertFalse(restarted.recent)
        self.memory.command("/new")
        self.assertFalse(self.memory.recent)
        self.assertEqual(self.memory.notes, restarted.notes)
        self.memory.command("/memory off")
        self.memory.record("ignored", "ignored")
        with self.memory.for_task():
            self.assertFalse(context_prefix())
        self.memory.command("/memory on")
        self.assertEqual(self.memory.notes, restarted.notes)
        self.memory.command("/memory clear")
        self.assertFalse(self.path.exists())
        self.assertFalse(self.memory.notes)

    def test_bounded_user_context_is_reset_on_failure(self):
        self.memory.command("/remember Use plain language")
        for i in range(15):
            self.memory.record(f"Turn {i} " + "x" * 900, "Answer " + "z" * 500)
        self.assertEqual(len(self.memory.recent), 6)
        with self.assertRaises(RuntimeError), self.memory.for_task():
            self.assertLess(len(context_prefix()), 2500)
            for prompt in (
                build_plan_prompt("Next"),
                build_action_prompt("Next"),
                build_verify_prompt("Next", [], []),
            ):
                self.assertIn("Turn 14", prompt)
                self.assertIn("Use plain language", prompt)
                self.assertNotIn("Turn 8", prompt)
                self.assertIn("Next", prompt)
            system = build_instructions(
                Settings(bar=True),
                SimpleNamespace(point_width=600, point_height=350),
                "points",
            )
            self.assertNotIn("Turn 14", system)
            self.assertNotIn("Use plain language", system)
            raise RuntimeError("provider failed")
        self.assertEqual(context_prefix(), "")

    def test_no_sensitive_words_urls_or_local_typing_in_history(self):
        self.memory.record("Use password sample", "OK")
        self.memory.record("Review", "API key: abc")
        self.memory.record("Partial", "(stopped after 1 steps)")
        self.assertFalse(self.memory.recent)
        self.memory.command("/remember password sample")
        self.assertFalse(self.path.exists())
        self.memory.record("Check https://example.test/doc?private=1", "Done")
        ex = Executor(Mock(background=False), SafetyGate(mode="auto"))
        for task in ['type "private message"', "open https://example.test/private"]:
            out = try_direct(
                task, capture=SimpleNamespace(background=True), executor=ex
            )
            self.memory.record(task, out.text, direct=out)
        with self.memory.for_task():
            self.assertNotIn("private", context_prefix())
            self.assertNotIn("example.test", context_prefix())
            self.assertIn("content omitted", context_prefix())

    def test_fresh_label_lookup_declines_missing_and_ambiguous_targets(self):
        inp = Mock(background=False)
        ex = Executor(inp, SafetyGate(mode="auto"), overlay=Mock(automatic=False))
        capture = Mock(
            background=False, observe_mode="ui", point_width=600, point_height=400
        )
        capture.targets.return_value = [Target(1, "Save", 10, 10, 60, 20)]
        out = try_direct("highlight Save", capture=capture, executor=ex)
        self.memory.record("highlight Save", out.text, direct=out)
        self.assertEqual(self.memory.last_label, "Save")
        kwargs = dict(
            capture=capture,
            executor=ex,
            bar_session=True,
            previous_label=self.memory.last_label,
            has_context=True,
        )
        capture.targets.return_value = [Target(1, "Save", 200, 30, 60, 20)]
        try_direct("click it", **kwargs)
        inp.click.assert_called_once_with(230, 40, button="left", count=1, keys=[])
        capture.targets.return_value += [Target(2, "Save", 5, 5, 60, 20)]
        with self.assertRaises(LabelError):
            try_direct("click it", **kwargs)
        capture.targets.return_value = [Target(3, "Save As", 1, 2, 30, 20)]
        with self.assertRaises(LabelError):
            try_direct("click it", **kwargs)
        with self.assertRaises(LabelError):
            try_direct("click it", capture=capture, executor=ex, bar_session=True)
        self.assertEqual(inp.click.call_count, 1)
        capture.grab.assert_not_called()

    def test_model_and_voice_share_context_and_bar_commands_stay_local(self):
        settings = Settings(bar=True, provider="gemini", gemini_api_key="fixture")
        bar = Mock(enabled=True)
        bar.next_event.side_effect = [
            {"event": "submit", "text": "/remember Use headings"},
            {"event": "submit", "text": "Which draft is open?"},
            {"event": "voice", "wav_base64": ""},
            {"event": "submit", "text": "/new"},
            {"event": "submit", "text": "What now?"},
            {"event": "submit", "text": "/memory off"},
            {"event": "submit", "text": "What is visible?"},
            {"event": "quit"},
        ]
        prompts = []

        def reply(task):
            prompts.append(build_plan_prompt(task))
            return "Draft Blue"

        with patch("skydive.Settings.from_env", return_value=settings), patch(
            "bar_memory.note_path", return_value=self.path
        ), patch("safety.AbortController.start"), patch(
            "bar.CommandBar", return_value=bar
        ), patch("overlay.Overlay"), patch("input_mac.MacInput"), patch(
            "screen.ScreenCapture"
        ) as capture, patch("gemini_agent.GeminiAgent.run", side_effect=reply), patch(
            "voice.transcribe", return_value="Summarize that draft"
        ), patch("openai.OpenAI"), redirect_stdout(io.StringIO()):
            settings.voice = True
            settings.api_key = "sk-fixture"
            capture.return_value.point_width = 800
            capture.return_value.point_height = 600
            self.assertEqual(skydive.main([]), 0)
        self.assertEqual(len(prompts), 4)
        self.assertIn("Use headings", prompts[0])
        self.assertIn("Which draft is open?", prompts[1])
        self.assertIn("Draft Blue", prompts[1])
        self.assertIn("Summarize that draft", prompts[1])
        self.assertNotIn("Draft Blue", prompts[2])
        self.assertIn("Use headings", prompts[2])
        self.assertNotIn("Use headings", prompts[3])
        self.assertNotIn("Draft Blue", prompts[3])
        self.assertEqual(context_prefix(), "")
        self.assertEqual(bar.memory_status, "Memory off")
