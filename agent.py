"""OpenAI agent loops: native computer tool and vision function-calling fallback."""

from __future__ import annotations

import json
from typing import Any, Callable

from openai import (
    APIConnectionError,
    APIStatusError,
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    RateLimitError,
)

from config import Settings, build_instructions
from errors import AgentError
from safety import AbortController, AbortedError, DeclinedError, SafetyGate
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


def _with_runtime(instructions: str) -> str:
    context = runtime_context()
    return f"{instructions}\n\n{context}" if context else instructions


def _get(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def friendly_api_error(exc: Exception) -> str:
    message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    status = getattr(exc, "status_code", None)
    if isinstance(exc, AuthenticationError) or status == 401:
        return "OpenAI rejected the API key (401). Check OPENAI_API_KEY in .env or your environment."
    if isinstance(exc, RateLimitError) or status == 429:
        return f"OpenAI rate limit or quota exceeded (429): {message}"
    if isinstance(exc, NotFoundError) or status == 404:
        return (
            f"Model or tool unavailable (404): {message}\n"
            "Check that your API key has access to SKYDIVE_MODEL. Try --model gpt-6.2-sol, "
            "--model computer-use-preview, or --vision."
        )
    if isinstance(exc, BadRequestError) or status == 400:
        return (
            f"OpenAI rejected the request (400): {message}\n"
            "If the error mentions the computer tool, try --model gpt-6.2-sol, "
            "--model computer-use-preview, or --vision."
        )
    return f"OpenAI API error{'' if status is None else f' ({status})'}: {message}"


def _wait_interruptible(abort: AbortController, seconds: float) -> None:
    if seconds <= 0:
        return
    if abort.wait(seconds):
        abort.check()


def call_with_retry(fn: Callable[[], Any], abort: AbortController, attempts: int = 4) -> Any:
    """Run an API call with retries for transient errors and abort awareness."""
    delay = 1.5
    last: Exception | None = None
    for i in range(attempts):
        abort.check()
        try:
            return fn()
        except (AuthenticationError, NotFoundError, BadRequestError) as exc:
            raise AgentError(friendly_api_error(exc)) from exc
        except RateLimitError as exc:
            last = exc
        except APIConnectionError as exc:
            last = exc
        except APIStatusError as exc:
            if exc.status_code >= 500:
                last = exc
            else:
                raise AgentError(friendly_api_error(exc)) from exc
        if i < attempts - 1:
            print(f"  [api] transient error ({type(last).__name__ if last else 'unknown'}); retrying in {delay:.1f}s...")
            _wait_interruptible(abort, delay)
            delay *= 2
    assert last is not None
    raise AgentError(friendly_api_error(last)) from last


def _collect_texts(output: Any) -> list[str]:
    texts: list[str] = []
    for item in output:
        if _get(item, "type") != "message":
            continue
        for part in (_get(item, "content") or []):
            if _get(part, "type") in ("output_text", "text", "refusal"):
                text = _get(part, "text") or _get(part, "refusal")
                if text:
                    texts.append(str(text))
    return texts


def _observation(shot, detail=None):
    parts = []
    if shot.image_url:
        parts.append({"type": "input_image", "image_url": shot.image_url, **(detail or {})})
    if getattr(shot, "context", ""):
        parts.append({"type": "input_text", "text": shot.context})
    return parts


def _openai_plain_text(
    client,
    model: str,
    system_text: str,
    prompt: str,
    shot,
    detail: dict,
    abort: AbortController,
) -> str:
    """Make a tool-free Responses API call for planning or verification."""
    params: dict[str, Any] = {
        "model": model,
        "instructions": system_text,
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt},
                    *_observation(shot, detail),
                ],
            }
        ],
    }
    response = call_with_retry(
        lambda: request(params, lambda: client.responses.create(**params)), abort
    )
    texts = _collect_texts(response.output)
    if not texts:
        raise AgentError("OpenAI returned no text for planning/verification.")
    return "\n".join(t.strip() for t in texts).strip()


def _openai_plan(
    client,
    model: str,
    instructions: str,
    shot,
    task: str,
    abort: AbortController,
    detail: dict,
    must_act: bool = False,
):
    raw = _openai_plain_text(
        client,
        model,
        instructions + "\n\n" + PLAN_SYSTEM_EXTRA,
        build_plan_prompt(task, must_act=must_act),
        shot,
        detail,
        abort,
    )
    return decode_plan_text(raw)


def _openai_verify(
    client,
    model: str,
    instructions: str,
    shot,
    task: str,
    milestones: list[str],
    completed: list[str],
    abort: AbortController,
    detail: dict,
):
    raw = _openai_plain_text(
        client,
        model,
        instructions + "\n\n" + VERIFY_SYSTEM_EXTRA,
        build_verify_prompt(task, milestones, completed),
        shot,
        detail,
        abort,
    )
    return decode_verify_text(raw)


class ComputerAgent:
    """Runs the native OpenAI computer tool (``computer`` or ``computer_use_preview``)."""

    def __init__(
        self,
        client,
        settings: Settings,
        capture,
        executor,
        safety: SafetyGate,
        abort: AbortController,
        overlay=None,
        mode: str = "computer",
        on_status: Callable[[str, str], None] | None = None,
    ) -> None:
        self.client = client
        self.settings = settings
        self.capture = capture
        self.executor = executor
        self.safety = safety
        self.abort = abort
        self.overlay = overlay
        self.mode = mode  # "computer" (current tool) | "preview" (legacy computer-use-preview)
        self.capture_mode = "native" if mode == "computer" else "points"
        self.on_status = on_status

    def _emit(self, kind: str, text: str) -> None:
        if self.on_status is not None:
            try:
                self.on_status(kind, text)
            except Exception:
                pass

    def _tool(self) -> dict:
        if self.mode == "preview":
            return {
                "type": "computer_use_preview",
                "display_width": self.capture.point_width,
                "display_height": self.capture.point_height,
                "environment": "browser" if self.settings.background and not self.settings.background_app else "mac",
            }
        return {"type": "computer"}

    def _tools(self) -> list[dict]:
        tools = [self._tool()]
        if runtime_context():
            tools.extend(
                [
                    {
                        "type": "function",
                        "name": "write_note",
                        "description": "Save data, partial results, status or errors in the task scratchpad.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string"},
                                "value": {"type": "string"},
                            },
                            "required": ["key", "value"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "type": "function",
                        "name": "read_notes",
                        "description": "Read the current task scratchpad.",
                        "parameters": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                    },
                    {
                        "type": "function",
                        "name": "remember",
                        "description": "Save a durable user preference or app rule for future tasks.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string"},
                                "value": {"type": "string"},
                            },
                            "required": ["key", "value"],
                            "additionalProperties": False,
                        },
                    },
                ]
            )
        return tools

    def _plan(self, instructions, shot, task, detail, must_act=False):
        return _openai_plan(
            self.client,
            self.settings.model,
            instructions,
            shot,
            task,
            self.abort,
            detail,
            must_act=must_act,
        )

    def _verify(self, instructions, shot, task, milestones, completed, detail):
        return _openai_verify(
            self.client,
            self.settings.model,
            instructions,
            shot,
            task,
            milestones,
            completed,
            self.abort,
            detail,
        )

    def run(self, task: str) -> str:
        instructions = build_instructions(self.settings, self.capture, self.capture_mode)
        detail = {"detail": "original"} if self.capture_mode == "native" else {}
        shot = self.capture.screenshot(self.capture_mode)

        self._emit("thinking", "Planning task…")
        mode, answer, milestones = self._plan(instructions, shot, task, detail)
        if mode == "answer" and looks_actionable(task):
            mode, answer, milestones = self._plan(
                instructions, shot, task, detail, must_act=True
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
        input_items: list[dict] = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": build_action_prompt(task, milestones, completed)},
                    *_observation(shot, detail),
                ],
            }
        ]
        previous_id: str | None = None
        final_text = ""

        for step in range(1, self.settings.max_steps + 1):
            self.abort.check()
            self._emit("thinking", f"Step {step}: thinking…")
            params: dict[str, Any] = {
                "model": self.settings.model,
                "tools": self._tools(),
                "instructions": _with_runtime(instructions + "\n\n" + ACTION_SYSTEM_EXTRA),
                "input": input_items,
                "truncation": "auto",
            }
            if previous_id:
                params["previous_response_id"] = previous_id
            response = call_with_retry(
                lambda: request(params, lambda: self.client.responses.create(**params)), self.abort
            )
            previous_id = response.id

            calls: list[Any] = []
            memory_calls: list[Any] = []
            for item in response.output:
                if _get(item, "type") == "computer_call":
                    calls.append(item)
                elif _get(item, "type") == "function_call" and _get(item, "name") in (
                    "write_note",
                    "read_notes",
                    "remember",
                ):
                    memory_calls.append(item)
            texts = _collect_texts(response.output)
            for text in texts:
                print(f"\n🤖 {text.strip()}")
            if texts:
                final_text = "\n".join(t.strip() for t in texts).strip()

            if not calls and not memory_calls:
                print(f"  [{step:02d}] checking completion…")
                self._emit("thinking", "Checking completion…")
                shot = verification_shot(self.capture, shot)
                complete, missing, summary = self._verify(
                    instructions, shot, task, milestones, completed, detail
                )
                note_verification(complete, missing)
                if complete:
                    return final_text or summary or "(finished with no reply)"
                missing_text = "; ".join(missing)
                print(f"  [verify] incomplete: {missing_text}")
                completed.append(f"Completion check failed; missing: {missing_text}")
                feedback = (
                    "The completion check said the task is NOT complete. Missing: "
                    + missing_text
                    + ". Continue taking desktop actions now; do not finish until every "
                    "milestone is actually completed and verified."
                )
                input_items = [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": feedback},
                            *_observation(shot, detail),
                        ],
                    }
                ]
                continue

            output_items: list[dict] = []
            for memory_call in memory_calls:
                self.abort.check()
                name = str(_get(memory_call, "name"))
                raw_args = _get(memory_call, "arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    args = {}
                try:
                    desc = self.executor.perform({"type": name, **args})
                    print(f"  [{step:02d}] {desc}")
                    result_text = f"ok: {desc}"
                except (AbortedError, DeclinedError):
                    raise
                except Exception as exc:
                    result_text = f"error: {exc}"
                output_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": _get(memory_call, "call_id"),
                        "output": result_text,
                    }
                )
            skipped = False
            for index, call in enumerate(calls):
                self.abort.check()
                actions = _get(call, "actions") or []
                if not actions:
                    single = _get(call, "action")
                    actions = [single] if single is not None else []
                checks = list(_get(call, "pending_safety_checks") or [])
                if checks:
                    self.safety.approve_safety_checks(checks)

                if index and self.executor.observer is not None:
                    skipped = True
                    actions = []
                for action in actions:
                    self.abort.check()
                    try:
                        desc = self.executor.perform(action)
                        print(f"  [{step:02d}] {desc}")
                        self._emit("acting", desc)
                        completed.append(desc)
                    except (AbortedError, DeclinedError):
                        raise
                    except Exception as exc:
                        print(f"  [{step:02d}] ⚠  action failed: {exc}")
                        completed.append(f"Action failed: {exc}")
                        skipped = True
                        break

                shot, _, _ = after_action(self.capture, self.settings, self.abort, self.overlay, self.capture_mode)
                output_item: dict[str, Any] = {
                    "type": "computer_call_output",
                    "call_id": _get(call, "call_id"),
                    "output": {
                        "type": "computer_screenshot",
                        "image_url": shot.image_url,
                        **detail,
                    },
                }
                if checks:
                    output_item["acknowledged_safety_checks"] = [
                        {
                            "id": _get(c, "id"),
                            "code": _get(c, "code"),
                            "message": _get(c, "message"),
                        }
                        for c in checks
                    ]
                output_items.append(output_item)

            if skipped:
                output_items.append({"role": "user", "content": [{"type": "input_text",
                    "text": "Some queued actions were skipped. Check the current state before acting."}]})
            if getattr(shot, "context", ""):
                output_items.append({"role": "user", "content": [{"type": "input_text", "text": shot.context}]})

            input_items = output_items

        suffix = f"\n{final_text}" if final_text else ""
        return f"(stopped after {self.settings.max_steps} steps){suffix}"


VISION_TOOL = {
    "type": "function",
    "name": "computer",
    "description": (
        "Perform a mouse or keyboard action on the configured target. Canvas coordinates match "
        "screen points 1:1 (top-left origin). Action values: "
        "click (x,y), double_click (x,y), right_click (x,y), move (x,y), drag (x,y to x2,y2), "
        "scroll (x,y,scroll_x,scroll_y; positive scroll_y scrolls down, positive scroll_x scrolls right), "
        "type (text), keypress (keys, e.g. ['CMD','A']), wait (optional seconds), "
        "open (text = exact app name, optional path = project/folder/file to open in it), "
        "open_url (text = http/https URL), search_web (text = query), "
        "write_note (key, value = save data/step/error to task scratchpad), "
        "read_notes (no extra fields), remember (key, value = save long-term preference/rule), "
        "screenshot. "
        "You may call this tool several times in one response to batch predictable actions; "
        "they execute in order, then a fresh observation is returned."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "click", "double_click", "right_click", "move", "drag",
                    "scroll", "type", "keypress", "wait", "screenshot",
                    "open", "open_url", "search_web",
                    "write_note", "read_notes", "remember",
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
    },
}


def tool_args_to_action(args: dict, point_width: int, point_height: int) -> dict:
    act = str(args.get("action", "")).lower()
    if act == "click":
        return {"type": "click", "x": args["x"], "y": args["y"], "button": "left", "keys": []}
    if act == "right_click":
        return {"type": "click", "x": args["x"], "y": args["y"], "button": "right", "keys": []}
    if act == "double_click":
        return {"type": "double_click", "x": args["x"], "y": args["y"]}
    if act == "move":
        return {"type": "move", "x": args["x"], "y": args["y"]}
    if act == "drag":
        return {
            "type": "drag",
            "path": [
                {"x": args["x"], "y": args["y"]},
                {"x": args["x2"], "y": args["y2"]},
            ],
        }
    if act == "scroll":
        return {
            "type": "scroll",
            "x": args.get("x", point_width // 2),
            "y": args.get("y", point_height // 2),
            "scroll_x": args.get("scroll_x", 0),
            "scroll_y": args.get("scroll_y", 0),
        }
    if act == "type":
        return {"type": "type", "text": str(args.get("text", ""))}
    if act == "keypress":
        return {"type": "keypress", "keys": [str(k) for k in args.get("keys", [])]}
    if act == "wait":
        if args.get("seconds") is not None:
            seconds = max(1, min(10, int(args.get("seconds", 1))))
            return {"type": "wait", "seconds": seconds}
        return {"type": "wait"}
    if act == "screenshot":
        return {"type": "screenshot"}
    if act == "open":
        name = str(args.get("text", "")).strip()
        if not name:
            raise ValueError("open needs an app name in text")
        action = {"type": "open", "text": name}
        path = str(args.get("path", "")).strip()
        if path:
            action["path"] = path
        return action
    if act == "open_url":
        url = str(args.get("text", "")).strip()
        if not url:
            raise ValueError("open_url needs a URL in text")
        return {"type": "open_url", "text": url}
    if act == "search_web":
        query = str(args.get("text", "")).strip()
        if not query:
            raise ValueError("search_web needs a query in text")
        from urllib.parse import quote_plus

        return {"type": "open_url", "text": "https://www.google.com/search?q=" + quote_plus(query)}
    if act == "write_note":
        key = str(args.get("key") or args.get("text") or "note").strip()
        value = str(args.get("value") or args.get("text") or "").strip()
        if not value:
            raise ValueError("write_note needs a value")
        return {"type": "write_note", "key": key, "value": value}
    if act == "read_notes":
        return {"type": "read_notes"}
    if act == "remember":
        key = str(args.get("key") or "preference").strip()
        value = str(args.get("value") or args.get("text") or "").strip()
        if not value:
            raise ValueError("remember needs a value")
        return {"type": "remember", "key": key, "value": value}
    raise ValueError(f"Unknown computer action: {act!r}")


class VisionAgent:
    """Fallback loop for models that only support chat/vision + function calling."""

    def __init__(
        self,
        client,
        settings: Settings,
        capture,
        executor,
        safety: SafetyGate,
        abort: AbortController,
        overlay=None,
        on_status: Callable[[str, str], None] | None = None,
    ) -> None:
        self.client = client
        self.settings = settings
        self.capture = capture
        self.executor = executor
        self.safety = safety
        self.abort = abort
        self.overlay = overlay
        self.on_status = on_status

    def _emit(self, kind: str, text: str) -> None:
        if self.on_status is not None:
            try:
                self.on_status(kind, text)
            except Exception:
                pass

    def _plan(self, instructions, shot, task, must_act=False):
        return _openai_plan(
            self.client,
            self.settings.vision_model,
            instructions,
            shot,
            task,
            self.abort,
            {},
            must_act=must_act,
        )

    def _verify(self, instructions, shot, task, milestones, completed):
        return _openai_verify(
            self.client,
            self.settings.vision_model,
            instructions,
            shot,
            task,
            milestones,
            completed,
            self.abort,
            {},
        )

    def run(self, task: str) -> str:
        instructions = build_instructions(self.settings, self.capture, "points")
        shot = self.capture.screenshot("points")

        self._emit("thinking", "Planning task…")
        mode, answer, milestones = self._plan(instructions, shot, task)
        if mode == "answer" and looks_actionable(task):
            mode, answer, milestones = self._plan(
                instructions, shot, task, must_act=True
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
        input_items: list[dict] = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": build_action_prompt(task, milestones, completed)},
                    *_observation(shot),
                ],
            }
        ]
        previous_id: str | None = None
        final_text = ""

        for step in range(1, self.settings.max_steps + 1):
            self.abort.check()
            self._emit("thinking", f"Step {step}: thinking…")
            params: dict[str, Any] = {
                "model": self.settings.vision_model,
                "tools": [VISION_TOOL],
                "instructions": _with_runtime(instructions + "\n\n" + ACTION_SYSTEM_EXTRA),
                "input": input_items,
                "truncation": "auto",
            }
            if previous_id:
                params["previous_response_id"] = previous_id
            response = call_with_retry(
                lambda: request(params, lambda: self.client.responses.create(**params)), self.abort
            )
            previous_id = response.id

            tool_calls: list[Any] = []
            for item in response.output:
                if _get(item, "type") == "function_call" and _get(item, "name") == "computer":
                    tool_calls.append(item)
            texts = _collect_texts(response.output)
            for text in texts:
                print(f"\n🤖 {text.strip()}")
            if texts:
                final_text = "\n".join(t.strip() for t in texts).strip()

            if not tool_calls:
                print(f"  [{step:02d}] checking completion…")
                self._emit("thinking", "Checking completion…")
                shot = verification_shot(self.capture, shot)
                complete, missing, summary = self._verify(
                    instructions, shot, task, milestones, completed
                )
                note_verification(complete, missing)
                if complete:
                    return final_text or summary or "(finished with no reply)"
                missing_text = "; ".join(missing)
                print(f"  [verify] incomplete: {missing_text}")
                completed.append(f"Completion check failed; missing: {missing_text}")
                feedback = (
                    "The completion check said the task is NOT complete. Missing: "
                    + missing_text
                    + ". Continue taking desktop actions now; do not finish until every "
                    "milestone is actually completed and verified."
                )
                input_items = [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": feedback},
                            *_observation(shot),
                        ],
                    }
                ]
                continue

            outputs: list[dict] = []
            for tc in tool_calls:
                self.abort.check()
                raw_args = _get(tc, "arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    args = {}
                try:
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
                outputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": _get(tc, "call_id"),
                        "output": result_text,
                    }
                )

            shot, _, _ = after_action(self.capture, self.settings, self.abort, self.overlay, "points")
            outputs.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Observation after the last action(s). Continue the task, or reply with a summary if done.",
                        },
                        *_observation(shot),
                    ],
                }
            )
            input_items = outputs

        suffix = f"\n{final_text}" if final_text else ""
        return f"(stopped after {self.settings.max_steps} steps){suffix}"
