"""Google Gemini provider loop (generateContent + structured JSON actions).

Talks directly to the Generative Language REST API with the stdlib HTTP client,
so no extra SDK is required. Each goal is first planned into milestones, then
executed one validated action per observation. A ``done`` reply is accepted
only after a separate completion check confirms the whole job is finished.
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from agent import AgentError, _wait_interruptible, tool_args_to_action
from config import Settings, build_instructions
from safety import AbortController, AbortedError, DeclinedError, SafetyGate
from screen import split_data_url
from ui_state import after_action, verification_shot
from usage import request
from workflow import (
    PLAN_SCHEMA,
    PLAN_SYSTEM_EXTRA,
    VERIFY_SCHEMA,
    VERIFY_SYSTEM_EXTRA,
    build_action_prompt,
    build_plan_prompt,
    build_verify_prompt,
    decode_plan_text,
    decode_verify_text,
    fallback_act_milestones,
    json_object as _json_object,
    looks_actionable,
    note_plan,
    note_verification,
)

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/"
MAX_RESPONSE_BYTES = 4_000_000
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)

ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "click",
                "double_click",
                "right_click",
                "move",
                "drag",
                "scroll",
                "type",
                "keypress",
                "wait",
                "screenshot",
                "open",
                "open_url",
                "search_web",
                "write_note",
                "read_notes",
                "remember",
                "done",
            ],
        },
        "x": {"type": "integer"},
        "y": {"type": "integer"},
        "x2": {"type": "integer"},
        "y2": {"type": "integer"},
        "text": {"type": "string"},
        "keys": {"type": "array", "items": {"type": "string"}},
        "scroll_x": {"type": "integer"},
        "scroll_y": {"type": "integer"},
        "seconds": {"type": "integer"},
        "key": {"type": "string"},
        "value": {"type": "string"},
        "path": {"type": "string"},
    },
    "required": ["action"],
    "additionalProperties": False,
}

GEMINI_SYSTEM_EXTRA = """Act within the configured target and its supported controls.
You must COMPLETE the user's task by taking concrete desktop and browser actions until the final result exists and is visibly verified.
Return exactly one JSON action object matching the schema. No markdown, no commentary, no tool calls.

Never reply with how-to instructions, explanations, advice, a plan, or an apology as "done". If the task requires doing something, your response MUST be a desktop action that advances the work now.
Keep going through every milestone: research/search, open or find the needed app, create/configure assets, process/edit, verify, deliver/upload/publish. Do not stop after opening an app, creating an empty project, or finishing one step.
- Only in desktop mode, use open (text = exact app name; optional path = project/folder/file path) for other apps. To open an existing project in VS Code, Antigravity, Cursor or another editor, pass text = app name and path = absolute project path; never put the path in text.
- Use search_web (text = query) or the browser address bar to research; use open_url for a known http(s) URL.
- Use wait (optional seconds, 1-10) when an app, page, render or generation needs time to load; repeat wait if needed.
- Use click, double_click, right_click, drag, scroll, type and keypress to operate the UI. Coordinates match canvas points 1:1 from top-left.
- Use write_note (key, value) to save copied data, partial results, sub-step status or errors in the task scratchpad; read_notes to reload them; remember (key, value) only for durable preferences or app rules.
- Inspect the working memory, scratchpad, task queue and reflection feedback injected in the prompt. If the screen did not change, try a different approach instead of repeating the same action.
- Stay within the configured target.
Use done ONLY after the entire user goal and all milestones are complete and visibly verified in the latest observation. In done, text is a short statement of what was actually completed, not advice."""


class GeminiAPIError(Exception):
    """HTTP or transport failure from the Gemini API."""

    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def model_id(settings: Settings) -> str:
    """Validate and normalize a bare Gemini model ID."""
    value = str(settings.gemini_model or "").strip()
    if value.startswith("models/"):
        value = value[len("models/"):]
    if (
        not value
        or ".." in value
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value)
    ):
        raise AgentError("Enter just the Gemini model ID in --model / SKYDIVE_GEMINI_MODEL.")
    return value


def friendly_gemini_error(exc: Exception) -> str:
    status = getattr(exc, "status", None)
    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    if status in (401, 403):
        return (
            f"Gemini rejected the credentials ({status}): {message}\n"
            "Check GEMINI_API_KEY."
        )
    if status == 404:
        return (
            f"Gemini returned 404: {message}\n"
            "Check the model ID (--model / SKYDIVE_GEMINI_MODEL) or list models for your key."
        )
    if status == 429:
        return f"Gemini rate limit or quota (429): {message}"
    if status in (400, 422):
        return (
            f"Gemini rejected the request ({status}): {message}\n"
            "The model must support image input and JSON structured responses. Try another model with --model."
        )
    return f"Gemini API error ({status or type(exc).__name__}): {message}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(200_000)
        data = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict):
                return str(error.get("message") or error)[:1000]
            if error:
                return str(error)[:1000]
        return raw.decode("utf-8", "replace")[:1000]
    except Exception:
        return str(exc.reason or exc)[:1000]


def generate_content(
    api_key: str,
    model: str,
    body: dict,
    timeout: float = 90.0,
) -> dict:
    """POST one generateContent request and return decoded JSON."""
    url = GEMINI_ENDPOINT + model + ":generateContent"
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in _REDIRECT_STATUSES:
            raise GeminiAPIError(exc.code, "Redirect rejected.") from exc
        raise GeminiAPIError(exc.code, _http_error_message(exc)) from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
        raise GeminiAPIError(None, str(getattr(exc, "reason", exc))) from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AgentError("The Gemini reply was too large. Nothing more was run for this step.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise GeminiAPIError(None, "Gemini returned malformed JSON.") from exc
    if not isinstance(data, dict):
        raise GeminiAPIError(None, "Gemini returned an unexpected response shape.")
    if data.get("error"):
        error = data["error"]
        if isinstance(error, dict):
            raise GeminiAPIError(
                error.get("code"), str(error.get("message") or error)
            )
        raise GeminiAPIError(None, str(error))
    return data


def _call_with_retry(fn: Callable[[], dict], abort: AbortController, attempts: int = 4) -> dict:
    delay = 1.5
    last: Exception | None = None
    for index in range(attempts):
        abort.check()
        try:
            return fn()
        except (AbortedError, AgentError):
            raise
        except GeminiAPIError as exc:
            status = exc.status
            retryable = status is None or status == 429 or (isinstance(status, int) and status >= 500)
            if status in (400, 401, 403, 404, 405, 413, 422):
                retryable = False
            if not retryable:
                raise AgentError(friendly_gemini_error(exc)) from exc
            last = exc
        except Exception as exc:
            name = type(exc).__name__
            retryable = isinstance(exc, (ConnectionError, TimeoutError)) or name in (
                "TimeoutError",
                "ConnectionError",
            )
            if not retryable:
                raise AgentError(friendly_gemini_error(exc)) from exc
            last = exc
        if index < attempts - 1:
            print(
                f"  [api] transient error ({type(last).__name__ if last else 'unknown'}); "
                f"retrying in {delay:.1f}s..."
            )
            _wait_interruptible(abort, delay)
            delay *= 2
    assert last is not None
    raise AgentError(friendly_gemini_error(last)) from last


def _response_text(data: dict) -> str:
    """Validate candidate/finish/safety shape and return concatenated text."""
    if not isinstance(data, dict):
        raise AgentError("Gemini returned an invalid response.")
    if data.get("error"):
        error = data["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise AgentError(f"Gemini API error: {message}")
    feedback = data.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        raise AgentError(f"Gemini blocked the request: {feedback['blockReason']}")
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1:
        raise AgentError("Gemini returned no usable candidate.")
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        raise AgentError("Gemini returned an invalid candidate.")
    finish = candidate.get("finishReason")
    if finish != "STOP":
        raise AgentError(f"Gemini stopped early ({finish or 'no finish reason'}).")
    ratings = candidate.get("safetyRatings")
    if isinstance(ratings, list) and any(
        isinstance(r, dict) and r.get("blocked") is True for r in ratings
    ):
        raise AgentError("Gemini blocked the reply with safety ratings.")
    content = candidate.get("content")
    if not isinstance(content, dict):
        raise AgentError("Gemini returned no content.")
    parts = content.get("parts")
    if not isinstance(parts, list):
        raise AgentError("Gemini returned no content parts.")
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        if isinstance(part.get("text"), str):
            texts.append(part["text"])
    raw = "".join(texts).strip()
    if not raw:
        raise AgentError("Gemini returned no content.")
    return raw


def _observation(shot):
    parts = []
    if shot.image_url:
        mime, data = split_data_url(shot.image_url)
        parts.append({"inlineData": {"mimeType": mime, "data": data}})
    if getattr(shot, "context", ""):
        parts.append({"text": shot.context})
    return parts


def build_request_body(
    settings: Settings,
    task: str,
    completed: list[str],
    shot,
    instructions: str,
    milestones: list[str] | None = None,
    feedback: str | None = None,
) -> dict:
    """Build a generateContent body for one observation."""
    prompt = build_action_prompt(task, milestones, completed, feedback)
    prompt = (
        prompt
        + "\nReturn the next single JSON action object now. "
        "Do not return done until every milestone is actually completed and verified."
    )
    return {
        "systemInstruction": {
            "parts": [{"text": instructions + "\n\n" + GEMINI_SYSTEM_EXTRA}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    *_observation(shot),
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": ACTION_SCHEMA,
            "maxOutputTokens": max(256, int(settings.max_tokens)),
            "temperature": 0,
        },
    }


def build_plan_body(
    settings: Settings,
    task: str,
    shot,
    instructions: str,
    must_act: bool = False,
) -> dict:
    """Build a generateContent body that classifies the task and plans milestones."""
    prompt = build_plan_prompt(task, must_act=must_act)
    return {
        "systemInstruction": {
            "parts": [{"text": instructions + "\n\n" + PLAN_SYSTEM_EXTRA}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    *_observation(shot),
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": PLAN_SCHEMA,
            "maxOutputTokens": min(max(512, int(settings.max_tokens)), 4096),
            "temperature": 0,
        },
    }


def build_verify_body(
    settings: Settings,
    task: str,
    milestones: list[str],
    completed: list[str],
    shot,
    instructions: str,
) -> dict:
    """Build a generateContent body that checks whether the task is complete."""
    prompt = build_verify_prompt(task, milestones, completed)
    return {
        "systemInstruction": {
            "parts": [{"text": instructions + "\n\n" + VERIFY_SYSTEM_EXTRA}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    *_observation(shot),
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": VERIFY_SCHEMA,
            "maxOutputTokens": min(max(512, int(settings.max_tokens)), 4096),
            "temperature": 0,
        },
    }


def decode_plan_response(data: dict) -> tuple[str, str, list[str]]:
    """Return (mode, answer, milestones) from a Gemini plan reply."""
    return decode_plan_text(_response_text(data))


def decode_verify_response(data: dict) -> tuple[bool, list[str], str]:
    """Return (complete, missing, summary) from a Gemini verification reply."""
    return decode_verify_text(_response_text(data))


def decode_response(
    data: dict,
    point_width: int,
    point_height: int,
) -> tuple[str, Any]:
    """Validate a Gemini reply and convert it to ("done", text) or ("action", dict)."""
    raw = _response_text(data)
    args = _json_object(raw)
    action_name = str(args.get("action", "")).lower()
    allowed = set(ACTION_SCHEMA["properties"]["action"]["enum"])
    if action_name not in allowed:
        raise AgentError(f"Gemini returned an unsupported action: {action_name or '(empty)'}.")
    if action_name == "done":
        summary = str(args.get("text", "")).strip()
        if not summary:
            raise AgentError("Gemini returned an empty answer.")
        return ("done", summary[:1600])
    args = dict(args)
    args["action"] = action_name
    try:
        action = tool_args_to_action(args, point_width, point_height)
    except (KeyError, TypeError, ValueError) as exc:
        raise AgentError(f"Gemini returned an incomplete {action_name} action: {exc}") from exc
    return ("action", action)


class GeminiAgent:
    """Plan, act, verify loop over Google's generateContent API."""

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
        self.client = client  # callable(body)->dict in tests; None uses real HTTP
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

    def _generate(self, body: dict) -> dict:
        if callable(self.client):
            return self.client(body)
        api_key = (self.settings.gemini_api_key or "").strip()
        if not api_key:
            raise AgentError("Missing GEMINI_API_KEY.")
        return generate_content(api_key, model_id(self.settings), body)

    def _request(self, body: dict) -> dict:
        return _call_with_retry(lambda: request(body, lambda: self._generate(body)), self.abort)

    def _plan(self, task: str, shot, instructions: str, must_act: bool = False):
        body = build_plan_body(
            self.settings, task, shot, instructions, must_act=must_act
        )
        return decode_plan_response(self._request(body))

    def _verify(
        self,
        task: str,
        milestones: list[str],
        completed: list[str],
        shot,
        instructions: str,
    ):
        body = build_verify_body(
            self.settings, task, milestones, completed, shot, instructions
        )
        return decode_verify_response(self._request(body))

    def run(self, task: str) -> str:
        instructions = build_instructions(self.settings, self.capture, self.capture_mode)
        shot = self.capture.screenshot(self.capture_mode)

        self._emit("thinking", "Planning task…")
        mode, answer, milestones = self._plan(task, shot, instructions)
        if mode == "answer" and looks_actionable(task):
            mode, answer, milestones = self._plan(task, shot, instructions, must_act=True)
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
        feedback: str | None = None
        final_text = ""

        for step in range(1, self.settings.max_steps + 1):
            self.abort.check()
            self._emit("thinking", f"Step {step}: thinking…")
            body = build_request_body(
                self.settings,
                task,
                completed,
                shot,
                instructions,
                milestones=milestones,
                feedback=feedback,
            )
            feedback = None
            api_started = time.monotonic()
            response = self._request(body)
            api_dt = time.monotonic() - api_started
            kind, value = decode_response(
                response, self.capture.point_width, self.capture.point_height
            )
            if kind == "done":
                print(f"  [{step:02d}] checking completion…")
                self._emit("thinking", "Checking completion…")
                shot = verification_shot(self.capture, shot)
                complete, missing, summary = self._verify(
                    task, milestones, completed, shot, instructions
                )
                note_verification(complete, missing)
                if complete:
                    final = str(value).strip() or summary or "Done."
                    return final[:1600]
                missing_text = "; ".join(missing)
                print(f"  [verify] incomplete: {missing_text}")
                completed.append(f"Completion check failed; missing: {missing_text}")
                feedback = (
                    "The completion check said the task is NOT complete. Missing: "
                    + missing_text
                    + ". Continue taking desktop actions now; do not return done until "
                    "every milestone is actually completed and verified."
                )
                continue

            self.abort.check()
            desc = ""
            try:
                desc = self.executor.perform(value)
                print(f"  [{step:02d}] {desc}")
                self._emit("acting", desc)
                completed.append(desc)
                final_text = desc
            except (AbortedError, DeclinedError):
                raise
            except Exception as exc:
                print(f"  [{step:02d}] ⚠  action failed: {exc}")
                completed.append(f"Action failed: {exc}")

            shot, settle_dt, capture_dt = after_action(
                self.capture, self.settings, self.abort, self.overlay, self.capture_mode
            )
            print(
                f"  [step {step:02d}] api {api_dt:.1f}s · "
                f"settle {settle_dt:.2f}s · capture {capture_dt:.2f}s"
            )

        suffix = f"\n{final_text}" if final_text else ""
        return f"(stopped after {self.settings.max_steps} steps){suffix}"
