"""Offline tests for the Google Gemini generateContent provider."""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import gemini_agent  # noqa: E402
from agent import AgentError  # noqa: E402
from executor import Executor  # noqa: E402
from gemini_agent import (  # noqa: E402
    ACTION_SCHEMA,
    GeminiAgent,
    build_request_body,
    decode_plan_response,
    decode_response,
    decode_verify_response,
    friendly_gemini_error,
    generate_content,
    looks_actionable,
    model_id,
)
from safety import AbortController, AbortedError, SafetyGate  # noqa: E402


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


class FakeCapture:
    point_width = 1512
    point_height = 982
    native_width = 3024
    native_height = 1964
    scale_x = 1.0
    scale_y = 1.0

    def __init__(self) -> None:
        self.modes: list[str] = []

    def screenshot(self, mode="points"):
        self.modes.append(mode)
        return type(
            "Shot",
            (),
            {"image_url": "data:image/jpeg;base64,AAAA", "width": 1512, "height": 982},
        )()


def reply(action: dict) -> dict:
    return {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {"role": "model", "parts": [{"text": json.dumps(action)}]},
            }
        ]
    }


def plan_reply(mode: str, answer: str = "", milestones=None) -> dict:
    return reply({"mode": mode, "answer": answer, "milestones": list(milestones or [])})


def verify_reply(complete: bool, missing=None, summary: str = "") -> dict:
    return reply({"complete": complete, "missing": list(missing or []), "summary": summary})


class RequestBodyTests(unittest.TestCase):
    def test_model_id_validation(self) -> None:
        self.assertEqual(model_id(config.Settings(gemini_model="gemini-4-pro")), "gemini-4-pro")
        self.assertEqual(
            model_id(config.Settings(gemini_model="models/gemini-4-pro")), "gemini-4-pro"
        )
        for bad in ("", "https://example.com/x", "../x", "a/b", "gemini 4"):
            with self.assertRaises(AgentError):
                model_id(config.Settings(gemini_model=bad))

    def test_body_has_image_task_schema_and_system_instruction(self) -> None:
        settings = config.Settings(gemini_model="gemini-4-pro", max_tokens=2048)
        shot = type("Shot", (), {"image_url": "data:image/png;base64,QUJD"})()
        body = build_request_body(settings, "Click Star", ["click left at (1, 2)"], shot, "BASE")
        self.assertEqual(
            body["contents"][0]["parts"][0]["inlineData"],
            {"mimeType": "image/png", "data": "QUJD"},
        )
        prompt = body["contents"][0]["parts"][1]["text"]
        self.assertIn("Click Star", prompt)
        self.assertIn("- click left at (1, 2)", prompt)
        self.assertNotIn("tools", body)
        system = body["systemInstruction"]["parts"][0]["text"]
        self.assertIn("BASE", system)
        self.assertIn("exactly one JSON action object", system)
        self.assertIn("Do not stop after opening an app", system)
        self.assertIn("never", system.lower())
        generation = body["generationConfig"]
        self.assertEqual(generation["responseMimeType"], "application/json")
        self.assertEqual(generation["responseJsonSchema"], ACTION_SCHEMA)
        self.assertEqual(generation["maxOutputTokens"], 2048)
        self.assertEqual(generation["temperature"], 0)

        planned = build_request_body(
            settings,
            "Create a video",
            ["open Chrome"],
            shot,
            "BASE",
            milestones=["Search topic", "Upload to channel"],
            feedback="Still missing upload.",
        )
        prompt2 = planned["contents"][0]["parts"][1]["text"]
        self.assertIn("1. Search topic", prompt2)
        self.assertIn("2. Upload to channel", prompt2)
        self.assertIn("Still missing upload.", prompt2)


class DecodeTests(unittest.TestCase):
    def test_done_and_action(self) -> None:
        self.assertEqual(
            decode_response(reply({"action": "done", "text": "Finished."}), 1512, 982),
            ("done", "Finished."),
        )
        kind, action = decode_response(
            reply({"action": "click", "x": 10, "y": 20}), 1512, 982
        )
        self.assertEqual(kind, "action")
        self.assertEqual(action, {"type": "click", "x": 10, "y": 20, "button": "left", "keys": []})

        kind, action = decode_response(
            reply({"action": "scroll", "scroll_y": 50}), 1512, 982
        )
        self.assertEqual(action["x"], 756)
        self.assertEqual(action["y"], 491)
        self.assertEqual(action["scroll_y"], 50)

    def test_thoughts_ignored_and_fence_tolerated(self) -> None:
        data = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "thinking...", "thought": True},
                            {"text": '```json\n{"action":"done","text":"ok"}\n```'},
                        ],
                    },
                }
            ]
        }
        self.assertEqual(decode_response(data, 1512, 982), ("done", "ok"))

    def test_rejections(self) -> None:
        cases = [
            {"promptFeedback": {"blockReason": "SAFETY"}},
            {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "{}"}]}}]},
            {"candidates": []},
            {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "safetyRatings": [{"blocked": True}],
                        "content": {"parts": [{"text": '{"action":"done","text":"x"}'}]},
                    }
                ]
            },
            {
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": "not json"}]}}
                ]
            },
            reply({"action": "fly"}),
            reply({"action": "done", "text": ""}),
            reply({"action": "click", "x": 10}),
        ]
        for data in cases:
            with self.assertRaises(AgentError):
                decode_response(data, 1512, 982)

    def test_plan_and_verify_decode(self) -> None:
        self.assertEqual(
            decode_plan_response(
                plan_reply("act", milestones=["Search", "Create", "Upload"])
            ),
            ("act", "", ["Search", "Create", "Upload"]),
        )
        self.assertEqual(
            decode_plan_response(plan_reply("answer", answer="VS Code is visible.")),
            ("answer", "VS Code is visible.", []),
        )
        self.assertEqual(
            decode_plan_response(plan_reply("act", milestones=[]))[2],
            ["Complete the requested task and verify the result."],
        )
        self.assertEqual(
            decode_verify_response(verify_reply(True, summary="Finished.")),
            (True, [], "Finished."),
        )
        complete, missing, _ = decode_verify_response(
            verify_reply(False, missing=["Upload video"])
        )
        self.assertFalse(complete)
        self.assertEqual(missing, ["Upload video"])
        with self.assertRaises(AgentError):
            decode_plan_response(plan_reply("answer", answer=""))

    def test_actionable_heuristic(self) -> None:
        for text in (
            "Create a restaurant website",
            "Create a video and upload it to my channel",
            "Can you open Notes and write a list?",
            "Please click Star",
            "I want you to build a landing page",
        ):
            self.assertTrue(looks_actionable(text), text)
        for text in (
            "What application is visible right now?",
            "How do I create a website?",
            "Describe this screen",
            "Can you explain what this button does?",
        ):
            self.assertFalse(looks_actionable(text), text)

    def test_new_actions_map_to_executor(self) -> None:
        kind, action = decode_response(reply({"action": "search_web", "text": "best pasta"}), 1512, 982)
        self.assertEqual(kind, "action")
        self.assertEqual(action["type"], "open_url")
        self.assertIn("q=best+pasta", action["text"])
        _, opened = decode_response(reply({"action": "open", "text": "Notes"}), 1512, 982)
        self.assertEqual(opened, {"type": "open", "text": "Notes"})
        _, waited = decode_response(reply({"action": "wait", "seconds": 4}), 1512, 982)
        self.assertEqual(waited, {"type": "wait", "seconds": 4})

    def test_friendly_errors(self) -> None:
        self.assertIn("GEMINI_API_KEY", friendly_gemini_error(gemini_agent.GeminiAPIError(401, "bad")))
        self.assertIn("model ID", friendly_gemini_error(gemini_agent.GeminiAPIError(404, "gone")))
        self.assertIn("rate limit", friendly_gemini_error(gemini_agent.GeminiAPIError(429, "slow")))
        self.assertIn("image input", friendly_gemini_error(gemini_agent.GeminiAPIError(400, "bad req")))


class HttpTests(unittest.TestCase):
    def test_generate_content_request_shape(self) -> None:
        calls = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n=-1):
                return json.dumps({"candidates": []}).encode()

        class FakeOpener:
            def open(self, request, timeout=90):
                calls.append((request, timeout))
                return FakeResponse()

        orig = gemini_agent._OPENER
        gemini_agent._OPENER = FakeOpener()
        try:
            data = generate_content("secret", "gemini-4-pro", {"contents": []})
        finally:
            gemini_agent._OPENER = orig
        self.assertEqual(data, {"candidates": []})
        request, timeout = calls[0]
        self.assertEqual(
            request.full_url,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-pro:generateContent",
        )
        self.assertEqual(request.get_header("X-goog-api-key"), "secret")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(timeout, 90.0)

    def test_generate_content_http_error(self) -> None:
        class FakeOpener:
            def open(self, request, timeout=90):
                body = io.BytesIO(json.dumps({"error": {"message": "nope"}}).encode())
                raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, body)

        orig = gemini_agent._OPENER
        gemini_agent._OPENER = FakeOpener()
        try:
            with self.assertRaises(gemini_agent.GeminiAPIError) as ctx:
                generate_content("k", "gemini-4-pro", {})
        finally:
            gemini_agent._OPENER = orig
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("nope", ctx.exception.message)


class GeminiAgentTests(unittest.TestCase):
    def _make(self, responses, max_steps=4):
        settings = config.Settings(
            provider="gemini",
            gemini_api_key="test-key",
            gemini_model="gemini-4-pro",
            max_steps=max_steps,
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
        calls = []

        def client(body):
            calls.append(body)
            item = responses[min(len(calls) - 1, len(responses) - 1)]
            if isinstance(item, Exception):
                raise item
            return item

        agent = GeminiAgent(
            client,
            settings,
            capture,
            executor,
            SafetyGate(auto_approve=True),
            AbortController(),
            overlay,
        )
        return agent, calls, fake_in, capture, overlay

    def test_loop_click_then_done_with_verification(self) -> None:
        agent, calls, fake_in, capture, overlay = self._make(
            [
                plan_reply("act", milestones=["Click the button", "Verify result"]),
                reply({"action": "click", "x": 50, "y": 60}),
                reply({"action": "done", "text": "Done!"}),
                verify_reply(True, summary="Verified."),
            ]
        )
        statuses = []
        agent.on_status = lambda kind, text: statuses.append((kind, text))
        result = agent.run("Click the button")
        self.assertEqual(result, "Done!")
        self.assertEqual(fake_in.calls[0], ("click", 50, 60, "left", 1, []))
        self.assertEqual(capture.modes, ["points", "points"])
        self.assertEqual(len(calls), 4)
        # calls[0] plan, [1] action after plan, [2] action after click, [3] verify
        action_prompt = calls[2]["contents"][0]["parts"][1]["text"]
        self.assertIn("Actions already taken", action_prompt)
        self.assertIn("click left at (50, 60)", action_prompt)
        self.assertIn("1. Click the button", action_prompt)
        verify_prompt = calls[3]["contents"][0]["parts"][1]["text"]
        self.assertIn("Is the entire task complete?", verify_prompt)
        self.assertIn("click left at (50, 60)", verify_prompt)
        self.assertIn(("thinking", "Planning task…"), statuses)
        self.assertIn(("thinking", "Step 1: thinking…"), statuses)
        self.assertIn(("acting", "click left at (50, 60)"), statuses)
        self.assertIn(("thinking", "Checking completion…"), statuses)
        self.assertIn(("hide",), overlay.calls)

    def test_answer_mode_skips_actions(self) -> None:
        agent, calls, fake_in, capture, overlay = self._make(
            [plan_reply("answer", answer="VS Code is visible.")]
        )
        result = agent.run("What application is visible right now?")
        self.assertEqual(result, "VS Code is visible.")
        self.assertEqual(len(calls), 1)
        self.assertEqual(fake_in.calls, [])
        self.assertEqual(capture.modes, ["points"])
        self.assertEqual(calls[0]["generationConfig"]["responseJsonSchema"]["properties"]["mode"]["enum"], ["answer", "act"])

    def test_premature_done_rejected_then_continues(self) -> None:
        agent, calls, fake_in, capture, overlay = self._make(
            [
                plan_reply("act", milestones=["Type the text", "Verify text"]),
                reply({"action": "done", "text": "Already done"}),
                verify_reply(False, missing=["Text not typed yet"]),
                reply({"action": "type", "text": "hello"}),
                reply({"action": "done", "text": "Typed hello"}),
                verify_reply(True, summary="Text visible."),
            ]
        )
        result = agent.run("Create text file with hello")
        self.assertEqual(result, "Typed hello")
        self.assertEqual(fake_in.calls, [("type", "hello")])
        self.assertEqual(len(calls), 6)
        hinted = calls[3]["contents"][0]["parts"][1]["text"]
        self.assertIn("NOT complete", hinted)
        self.assertIn("Text not typed yet", hinted)
        self.assertIn("1. Type the text", hinted)

    def test_actionable_request_forced_to_act_plan(self) -> None:
        agent, calls, fake_in, capture, overlay = self._make(
            [
                plan_reply("answer", answer="Sure, here is how to build it."),
                plan_reply("act", milestones=["Open browser", "Build site", "Verify site"]),
                reply({"action": "done", "text": "Built"}),  # verifier will reject then retry
                verify_reply(False, missing=["Site not built"]),
                verify_reply(True, summary="done"),
            ]
        )
        # With max_steps exhausted after the failed verification, it reports limit.
        agent.settings.max_steps = 1
        result = agent.run("Create a restaurant website")
        self.assertIn("stopped after 1 steps", result)
        self.assertIn('mode "act"', calls[1]["contents"][0]["parts"][1]["text"])

    def test_max_steps(self) -> None:
        agent, calls, fake_in, capture, overlay = self._make(
            [
                plan_reply("act", milestones=["Wait forever"]),
                reply({"action": "wait"}),
                reply({"action": "wait"}),
            ],
            max_steps=2,
        )
        result = agent.run("Wait around")
        self.assertIn("stopped after 2 steps", result)
        self.assertEqual(len(calls), 3)  # plan + 2 actions

    def test_abort_before_request(self) -> None:
        agent, calls, fake_in, capture, overlay = self._make(
            [plan_reply("act", milestones=["Do it"])]
        )
        agent.abort.abort("stop")
        with self.assertRaises(AbortedError):
            agent.run("task")
        self.assertEqual(calls, [])

    def test_invalid_reply_raises(self) -> None:
        agent, calls, fake_in, capture, overlay = self._make([{"candidates": []}])
        with self.assertRaises(AgentError):
            agent.run("task")


class GeminiConfigTests(unittest.TestCase):
    def test_provider_resolution_and_cli_model_routing(self) -> None:
        self.assertTrue(config.gemini_key_configured(config.Settings(gemini_api_key="k")))
        self.assertEqual(config.resolve_provider(config.Settings(gemini_api_key="k")), "gemini")
        auto_anthropic = config.Settings(
            gemini_api_key="g", anthropic_auth_token="a"
        )
        self.assertEqual(config.resolve_provider(auto_anthropic), "anthropic")
        forced = config.Settings(provider="gemini", gemini_api_key="g")
        self.assertEqual(config.resolve_provider(forced), "gemini")

        import skydive

        settings = config.Settings(provider="gemini", gemini_api_key="g")
        args = skydive.parse_args(["--provider", "gemini", "--model", "gemini-4-flash"])
        skydive.apply_cli(settings, args)
        self.assertEqual(settings.gemini_model, "gemini-4-flash")
        self.assertEqual(settings.provider, "gemini")


if __name__ == "__main__":
    unittest.main()
