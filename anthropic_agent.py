"""Anthropic-compatible provider loop (Messages API + custom ``computer`` tool).

Works with api.anthropic.com and Anthropic-format gateways/proxies such as
opencode.ai/inference/go/anthropic. Uses ordinary tool use with image input
instead of Anthropic's built-in computer-use tool, so it works with any model
that supports tools and vision.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

from agent import AgentError, VISION_TOOL, _wait_interruptible, tool_args_to_action
from config import Settings, build_instructions
from safety import AbortController, AbortedError, DeclinedError, SafetyGate
from screen import split_data_url
from ui_state import after_action, verification_shot
from usage import request
from workflow import (
    ACTION_SYSTEM_EXTRA,
    PLAN_SYSTEM_EXTRA,
    VERIFY_SYSTEM_EXTRA,
    build_action_prompt,
    build_plan_prompt,
    build_verify_prompt,
    decode_plan_text,
    decode_verify_text,
    fallback_act_milestones,
    looks_actionable,
    note_plan,
    note_verification,
    runtime_context,
)

_RETRYABLE_NAMES = {
    "APIConnectionError",
    "APITimeoutError",
    "InternalServerError",
    "RateLimitError",
}
_NON_RETRYABLE_STATUS = {400, 401, 403, 404, 405, 413, 422}


def _get(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _block_to_dict(block: Any) -> dict:
    """Serialize an SDK content block so it can be replayed in conversation history."""
    if isinstance(block, dict):
        return dict(block)
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    data: dict[str, Any] = {}
    for key in ("type", "text", "id", "name", "input", "thinking", "signature"):
        value = getattr(block, key, None)
        if value is not None:
            data[key] = value
    return data


def friendly_anthropic_error(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    name = type(exc).__name__
    if status in (401, 403) or name in ("AuthenticationError", "PermissionDeniedError"):
        return (
            f"Anthropic-compatible endpoint rejected the credentials ({status or name}): {message}\n"
            "Check ANTHROPIC_AUTH_TOKEN (or ANTHROPIC_API_KEY) and ANTHROPIC_BASE_URL."
        )
    if status == 404 or name == "NotFoundError":
        return (
            f"Anthropic-compatible endpoint returned 404: {message}\n"
            "Check ANTHROPIC_BASE_URL and the model name (--model / SKYDIVE_ANTHROPIC_MODEL)."
        )
    if status == 429 or name == "RateLimitError":
        return f"Anthropic-compatible endpoint rate limit or quota (429): {message}"
    if status in (400, 422) or name == "BadRequestError":
        return (
            f"Anthropic-compatible endpoint rejected the request ({status or '400'}): {message}\n"
            "The model must support tools and image input. Try another model with --model."
        )
    return f"Anthropic-compatible API error ({status or name}): {message}"


def _call_with_retry(fn, abort: AbortController, attempts: int = 4) -> Any:
    delay = 1.5
    last: Exception | None = None
    for i in range(attempts):
        abort.check()
        try:
            return fn()
        except (AbortedError, AgentError):
            raise
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            name = type(exc).__name__
            retryable = (
                name in _RETRYABLE_NAMES
                or isinstance(exc, (ConnectionError, TimeoutError))
                or (isinstance(status, int) and status >= 500)
            )
            if status in _NON_RETRYABLE_STATUS:
                retryable = False
            if not retryable:
                raise AgentError(friendly_anthropic_error(exc)) from exc
            last = exc
        if i < attempts - 1:
            print(
                f"  [api] transient error ({type(last).__name__ if last else 'unknown'}); "
                f"retrying in {delay:.1f}s..."
            )
            _wait_interruptible(abort, delay)
            delay *= 2
    assert last is not None
    raise AgentError(friendly_anthropic_error(last)) from last


def _retire_view(messages, shot):
    """Release stale images and UI rows without changing the original request or tool pairing."""
    latest = messages[-1]
    context = getattr(shot, "context", "")
    keep = [
        block for block in latest["content"]
        if block["type"] != "image" and not (context and block.get("text") == context)
    ]
    return [*messages[:-1], {**latest, "content": keep}]


class AnthropicAgent:
    """Vision + tool-use loop over an Anthropic-compatible ``/v1/messages`` endpoint."""

    def __init__(
        self,
        client,
        settings: Settings,
        capture,
        executor,
        safety: SafetyGate,
        abort: AbortController,
        overlay=None,
        on_status=None,
    ) -> None:
        self.client = client
        self.settings = settings
        self.capture = capture
        self.executor = executor
        self.safety = safety
        self.abort = abort
        self.overlay = overlay
        self.on_status = on_status
        self.capture_mode = "points"

    def _emit(self, kind: str, text: str) -> None:
        if self.on_status is not None:
            try:
                self.on_status(kind, text)
            except Exception:
                pass

    def _tool(self) -> dict:
        return {
            "name": VISION_TOOL["name"],
            "description": VISION_TOOL["description"],
            "input_schema": VISION_TOOL["parameters"],
        }

    @staticmethod
    def _observation(shot) -> list[dict]:
        parts = []
        if shot.image_url:
            media_type, data = split_data_url(shot.image_url)
            parts.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
        if getattr(shot, "context", ""):
            parts.append({"type": "text", "text": shot.context})
        return parts

    def _plain_text_call(self, system_text: str, content: list[dict], session_id: str) -> str:
        params: dict[str, Any] = {
            "model": self.settings.anthropic_model,
            "max_tokens": min(max(512, int(self.settings.max_tokens)), 4096),
            "system": system_text,
            "messages": [{"role": "user", "content": content}],
            "extra_headers": {"x-opencode-session": session_id},
        }
        response = _call_with_retry(
            lambda: request(params, lambda: self.client.messages.create(**params)), self.abort
        )
        texts: list[str] = []
        for block in list(_get(response, "content") or []):
            if _get(block, "type") == "text":
                text = _get(block, "text")
                if text:
                    texts.append(str(text))
        if not texts:
            raise AgentError("Anthropic returned no text for planning/verification.")
        return "\n".join(texts).strip()

    def _plan(self, instructions: str, session_id: str, shot, task: str, must_act: bool = False):
        raw = self._plain_text_call(
            instructions + "\n\n" + PLAN_SYSTEM_EXTRA,
            [
                *self._observation(shot),
                {"type": "text", "text": build_plan_prompt(task, must_act=must_act)},
            ],
            session_id,
        )
        return decode_plan_text(raw)

    def _verify(
        self,
        instructions: str,
        session_id: str,
        shot,
        task: str,
        milestones: list[str],
        completed: list[str],
    ):
        raw = self._plain_text_call(
            instructions + "\n\n" + VERIFY_SYSTEM_EXTRA,
            [
                *self._observation(shot),
                {"type": "text", "text": build_verify_prompt(task, milestones, completed)},
            ],
            session_id,
        )
        return decode_verify_text(raw)

    def run(self, task: str) -> str:
        instructions = build_instructions(self.settings, self.capture, self.capture_mode)
        # Stable per-conversation id; gateways like opencode Go require x-opencode-session.
        session_id = (os.environ.get("SKYDIVE_SESSION_ID") or "").strip() or uuid.uuid4().hex
        shot = self.capture.screenshot(self.capture_mode)

        self._emit("thinking", "Planning task…")
        mode, answer, milestones = self._plan(instructions, session_id, shot, task)
        if mode == "answer" and looks_actionable(task):
            mode, answer, milestones = self._plan(
                instructions, session_id, shot, task, must_act=True
            )
            if mode == "answer":
                mode = "act"
                milestones = fallback_act_milestones(task)
        if mode == "answer":
            return answer

        note_plan(milestones)
        print("\n📋 Plan:")
        for index, milestone in enumerate(milestones, 1):
            print(f"  {index}. {milestone}")

        completed: list[str] = []
        messages: list[dict] = [
            {
                "role": "user",
                "content": [
                    *self._observation(shot),
                    {"type": "text", "text": build_action_prompt(task, milestones, completed)},
                ],
            }
        ]
        final_text = ""

        for step in range(1, self.settings.max_steps + 1):
            self.abort.check()
            self._emit("thinking", f"Step {step}: thinking…")
            params: dict[str, Any] = {
                "model": self.settings.anthropic_model,
                "max_tokens": self.settings.max_tokens,
                "system": instructions + "\n\n" + ACTION_SYSTEM_EXTRA + ("\n\n" + runtime_context() if runtime_context() else ""),
                "tools": [self._tool()],
                "messages": messages,
                "extra_headers": {"x-opencode-session": session_id},
            }
            t_api = time.monotonic()
            response = _call_with_retry(
                lambda: request(params, lambda: self.client.messages.create(**params)), self.abort
            )
            api_dt = time.monotonic() - t_api

            messages = _retire_view(messages, shot)
            content_blocks = list(_get(response, "content") or [])
            texts: list[str] = []
            tool_calls: list[Any] = []
            for block in content_blocks:
                btype = _get(block, "type")
                if btype == "text":
                    text = _get(block, "text")
                    if text:
                        texts.append(str(text))
                elif btype == "tool_use":
                    tool_calls.append(block)

            for text in texts:
                print(f"\n🤖 {text.strip()}")
            final_text = "\n".join(t.strip() for t in texts).strip()

            if not tool_calls:
                print(f"  [{step:02d}] checking completion…")
                self._emit("thinking", "Checking completion…")
                shot = verification_shot(self.capture, shot)
                complete, missing, summary = self._verify(
                    instructions, session_id, shot, task, milestones, completed
                )
                note_verification(complete, missing)
                if complete:
                    return final_text or summary or "(finished with no reply)"
                missing_text = "; ".join(missing)
                print(f"  [verify] incomplete: {missing_text}")
                completed.append(f"Completion check failed; missing: {missing_text}")
                assistant_blocks = [_block_to_dict(b) for b in content_blocks]
                if not assistant_blocks and final_text:
                    assistant_blocks = [{"type": "text", "text": final_text}]
                if assistant_blocks:
                    messages.append({"role": "assistant", "content": assistant_blocks})
                feedback = (
                    "The completion check said the task is NOT complete. Missing: "
                    + missing_text
                    + ". Continue taking desktop actions now; do not finish until every "
                    "milestone is actually completed and verified."
                )
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            *self._observation(shot),
                            {"type": "text", "text": feedback},
                        ],
                    }
                )
                continue

            # Replay the assistant turn verbatim (including tool_use blocks).
            messages.append(
                {"role": "assistant", "content": [_block_to_dict(b) for b in content_blocks]}
            )

            tool_results: list[dict] = []
            for tc in tool_calls:
                self.abort.check()
                name = _get(tc, "name")
                tc_id = _get(tc, "id")
                raw_input = _get(tc, "input") or {}
                if name != "computer":
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tc_id,
                            "content": f"error: unknown tool {name!r}",
                            "is_error": True,
                        }
                    )
                    continue
                try:
                    args = dict(raw_input) if isinstance(raw_input, dict) else {}
                    action = tool_args_to_action(
                        args, self.capture.point_width, self.capture.point_height
                    )
                    desc = self.executor.perform(action)
                    print(f"  [{step:02d}] {desc}")
                    self._emit("acting", desc)
                    completed.append(desc)
                    result_text = f"ok: {desc}"
                except (AbortedError, DeclinedError):
                    raise
                except Exception as exc:
                    print(f"  [{step:02d}] ⚠  action failed: {exc}")
                    completed.append(f"Action failed: {exc}")
                    result_text = f"error: {exc}"
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": tc_id, "content": result_text}
                )

            shot, settle_dt, cap_dt = after_action(
                self.capture, self.settings, self.abort, self.overlay, self.capture_mode
            )
            print(
                f"  [step {step:02d}] api {api_dt:.1f}s · settle {settle_dt:.2f}s · capture {cap_dt:.2f}s"
            )

            user_content: list[dict] = list(tool_results)
            user_content.extend(self._observation(shot))
            user_content.append(
                {
                    "type": "text",
                    "text": (
                        "Observation after the last action(s). Continue the task, "
                        "or reply with a summary if done."
                    ),
                }
            )
            messages.append({"role": "user", "content": user_content})

        suffix = f"\n{final_text}" if final_text else ""
        return f"(stopped after {self.settings.max_steps} steps){suffix}"
