"""Tests for extended system-prompt policy blocks."""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from prompt_extensions import SECTION_ORDER, build_prompt_extension  # noqa: E402


class PromptExtensionTests(unittest.TestCase):
    def test_full_extension_covers_all_sections(self) -> None:
        text = build_prompt_extension("full")
        self.assertGreater(len(text), 5000)
        self.assertEqual(len(SECTION_ORDER), 11)
        for tag in (
            "core_behavior",
            "agent_operation",
            "computer_use",
            "browser_use",
            "memory",
            "safety_and_permissions",
            "visual_and_data_design",
            "code_and_project_work",
            "tools_skills_and_connectors",
            "office_and_documents",
            "web_research_and_runtime",
        ):
            self.assertIn(f"<{tag}>", text)
        for needle in (
            "named + specifics",
            "Never save sensitive personal information",
            "existing logins",
            "contract.sync",
            "Sources:",
            "viewBox",
            "simulator",
            "skills",
            "verify",
            "prompt injection",
            "suspicious by default",
            "move money",
        ):
            if needle == "contract.sync":
                self.assertIn("context.sync", text)
            else:
                self.assertIn(needle, text)

    def test_compact_and_off(self) -> None:
        compact = build_prompt_extension("compact")
        self.assertLess(len(compact), len(build_prompt_extension("full")) // 3)
        self.assertIn("<extended_agent_policy>", compact)
        self.assertEqual(build_prompt_extension("off"), "")

    def test_build_instructions_includes_policy_and_can_disable(self) -> None:
        capture = SimpleNamespace(point_width=800, point_height=600, layout=None)
        settings = config.Settings()
        prompt = config.build_instructions(settings, capture, "points")
        self.assertIn("<extended_agent_policy>", prompt)
        self.assertIn("<safety_and_permissions>", prompt)
        off = config.Settings(prompt_extensions="off")
        prompt_off = config.build_instructions(off, capture, "points")
        self.assertNotIn("<extended_agent_policy>", prompt_off)

    def test_cli_prompt_extension_flag(self) -> None:
        import skydive

        settings = config.Settings()
        skydive.apply_cli(settings, skydive.parse_args(["--prompt-extensions", "compact"]))
        self.assertEqual(settings.prompt_extensions, "compact")
        skydive.apply_cli(settings, skydive.parse_args(["--prompt-extensions", "off"]))
        self.assertEqual(settings.prompt_extensions, "off")


if __name__ == "__main__":
    unittest.main()
