"""Shared plan / act / verify workflow for all model providers."""

from __future__ import annotations

import json
import re
from typing import Any

from bar_memory import context_prefix as _bar_context_prefix
from errors import AgentError


def runtime_context() -> str:
    """Current task's structured working memory for prompts."""
    from runtime import current_runtime

    runtime = current_runtime()
    return runtime.system_context() if runtime is not None else ""


def context_prefix() -> str:
    """Bar context plus the 3-tier working memory for user/action prompts."""
    bar = _bar_context_prefix()
    state = runtime_context()
    if not state:
        return bar
    return (
        bar
        + "Agent working memory (use to stay consistent; verify screen-derived notes):\n"
        + state
        + "\n\n"
    )


def note_plan(milestones: list[str]) -> None:
    from runtime import current_runtime

    runtime = current_runtime()
    if runtime is not None:
        runtime.set_milestones(milestones)


def note_verification(complete: bool, missing: list[str]) -> None:
    from runtime import current_runtime

    runtime = current_runtime()
    if runtime is None:
        return
    if complete:
        runtime.verification_passed()
    else:
        runtime.verification_failed(missing)


def note_task_complete(summary: str) -> None:
    from runtime import current_runtime

    runtime = current_runtime()
    if runtime is not None:
        runtime.complete_task(summary)


def note_task_cancel(reason: str) -> None:
    from runtime import current_runtime

    runtime = current_runtime()
    if runtime is not None:
        runtime.cancel_task(reason)

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["answer", "act"]},
        "answer": {"type": "string"},
        "milestones": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["mode", "answer", "milestones"],
    "additionalProperties": False,
}

VERIFY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "complete": {"type": "boolean"},
        "missing": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["complete", "missing", "summary"],
    "additionalProperties": False,
}

ACTION_SYSTEM_EXTRA = """Act within the available target and its supported controls.
COMPLETE the user's task by taking concrete desktop/browser actions until the final result exists and is visibly verified.
Goals are planned into milestones. Keep going through every milestone: research/search, open or find the needed app, create/configure assets, process/edit, verify, deliver/upload/publish. Do not stop after opening an app, creating an empty project, or finishing one step.
Never reply with how-to instructions, advice, a plan, or an apology instead of taking actions. If the task needs something done, call the tool now and advance the work.
Use wait while pages load. Stay within the configured environment.
Check the active window title/current observation first. If the requested app/project/folder is already open, continue in it; do not search Finder/Spotlight or relaunch it. For "continue/resume", inspect current screen/project/files and recent notes and proceed.
To open an existing project/folder in an editor such as Visual Studio Code or Antigravity, use the open tool with text = exact app name and path = absolute project path (create the folder first if it does not exist); never pass the path as the app name. Verify the project window loaded before continuing.
Use write_note(key, value) to save copied data, partial results, sub-step status or errors in the task scratchpad; use read_notes when you need them again. Use remember(key, value) only for stable user preferences; for an app-specific rule use key "app:APPNAME". Inspect the working memory/scratchpad injected in each prompt and never repeat a failed approach blindly.
Reply without a tool call ONLY when the entire goal and every milestone are complete and visibly verified; that reply is a short summary of what was actually completed."""

PLAN_SYSTEM_EXTRA = """Before acting, classify the user's request and plan the whole job.
Return exactly one JSON object matching this schema:
{"mode":"answer|act","answer":"...","milestones":["..."]}
No markdown, no commentary.
- mode "answer": ONLY when the user asks a question that can be answered from the current observation or general knowledge and needs no desktop/browser changes. Put the final answer in answer, milestones [].
- mode "act": when the user asks you to do something on the computer (open, find, create, build, write, design, search, research, browse, download, install, generate, record, edit, render, send, post, publish, upload, update, delete, configure, buy, order, etc.). Set answer to "", and list 2-12 ordered, concrete milestones covering the ENTIRE job from discovery/research through setup, creation, processing, verification and delivery/upload/post. Include finding/opening the right app or website and checking the final result. Never plan to stop after opening an app, creating an empty project, or completing a single step.
Never choose "answer" when the user wants something done."""

VERIFY_SYSTEM_EXTRA = """You are checking whether a desktop task is genuinely complete.
Return exactly one JSON object matching this schema:
{"complete":true|false,"missing":["..."],"summary":"..."}
No markdown, no commentary.
Use the latest observation and the action history. Be strict:
- For a creation task, confirm the artifact actually exists with the requested content, not just an empty project or opened app.
- For research/writing, confirm the output is produced or saved where requested.
- For processing/editing/export, confirm the processed result exists.
- For upload/publish/post, confirm the success state in the destination (e.g. success/confirmation message), not just the upload page being open.
- For multi-step workflows, check every milestone.
Set complete true only when everything the user asked for is finished. Otherwise set complete false and list concrete missing items so the agent knows what to do next."""

_ACTION_VERBS = (
    r"open|find|create|build|make|write|design|search|research|browse|download|install|"
    r"generate|record|edit|cut|render|send|post|publish|upload|update|delete|move|click|"
    r"type|scroll|save|change|add|remove|start|run|set|configure|log\s*in|sign\s*in|"
    r"visit|analy[sz]e|test|deploy|schedule|buy|order|go\s+to|navigate|launch|use|do"
)
_ACTION_START = re.compile(rf"^(?:please\s+|now\s+)?(?:{_ACTION_VERBS})\b", re.IGNORECASE)
_POLITE_ACTION = re.compile(
    rf"^(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:{_ACTION_VERBS})\b",
    re.IGNORECASE,
)
_QUESTION_START = re.compile(
    r"^(?:what|which|who|where|when|why|how|is|are|was|were|does|do|did)\b",
    re.IGNORECASE,
)
_INFORMATIONAL_POLITE = re.compile(
    r"^(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"(?:tell|explain|describe|say|answer|summarize|summarise|list|translate|define|calculate)\b",
    re.IGNORECASE,
)
_HELP_ME = re.compile(r"\b(?:i\s+want\s+you\s+to|i\s+need\s+you\s+to|help\s+me\s+(?:to\s+)?)\b", re.IGNORECASE)


def looks_actionable(task: str) -> bool:
    """Heuristic guard so imperative requests are never answered with prose only."""
    text = str(task).strip()
    if not text:
        return False
    if _INFORMATIONAL_POLITE.match(text):
        return False
    if _QUESTION_START.match(text):
        return False
    if _ACTION_START.match(text):
        return True
    if _POLITE_ACTION.match(text):
        return True
    if _HELP_ME.search(text) and not _QUESTION_START.match(text):
        return True
    return False


def json_object(raw: str) -> dict:
    text = str(raw).strip()
    if text.startswith("```"):
        match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
        if match:
            text = match.group(1).strip()
    # Tolerate prose around a single JSON object (some providers ignore format hints).
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        obj = json.loads(text)
    except Exception as exc:
        raise AgentError("Model returned a reply that was not valid JSON.") from exc
    if not isinstance(obj, dict):
        raise AgentError("Model returned JSON that was not an object.")
    return obj


def build_plan_prompt(task: str, must_act: bool = False) -> str:
    prompt = context_prefix() + f"User task: {task}\n\nReturn the plan JSON."
    if must_act:
        prompt += (
            '\nThis request asks for work to be performed on the computer, not just an answer. '
            'Use mode "act" with concrete milestones.'
        )
    return prompt


def build_action_prompt(
    task: str,
    milestones: list[str] | None = None,
    completed: list[str] | None = None,
    feedback: str | None = None,
) -> str:
    plan_text = (
        "\n".join(f"{i}. {item}" for i, item in enumerate(milestones, 1))
        if milestones
        else "(complete the requested task end-to-end and verify the result)"
    )
    history = (
        "\n".join(f"- {entry}" for entry in completed) if completed else "(none yet)"
    )
    prompt = context_prefix() + (
        f"Task: {task}\n\n"
        f"Milestones to complete:\n{plan_text}\n\n"
        f"Actions already taken:\n{history}\n\n"
    )
    if feedback:
        prompt += f"Completion check feedback:\n{feedback}\n\n"
    prompt += (
        "Take the next step that advances the task. Complete every milestone across apps and websites; "
        "do not stop after opening an app or completing one step. Only reply with a final answer "
        "(without a tool call) when every milestone is actually completed and verified."
    )
    return prompt


def build_verify_prompt(task: str, milestones: list[str], completed: list[str]) -> str:
    plan_text = "\n".join(f"{i}. {item}" for i, item in enumerate(milestones, 1))
    history = "\n".join(f"- {entry}" for entry in completed) if completed else "(none yet)"
    return context_prefix() + (
        f"User task: {task}\n\n"
        f"Milestones:\n{plan_text}\n\n"
        f"Actions taken:\n{history}\n\n"
        "Check the latest observation and action history. Is the entire task complete? "
        "Return the verification JSON."
    )


def decode_plan_text(raw: str) -> tuple[str, str, list[str]]:
    obj = json_object(raw)
    mode = str(obj.get("mode", "")).lower()
    if mode not in ("answer", "act"):
        raise AgentError("Model returned an invalid plan mode.")
    answer = str(obj.get("answer", "")).strip()[:1600]
    milestones: list[str] = []
    raw_items = obj.get("milestones", [])
    if isinstance(raw_items, list):
        for item in raw_items[:16]:
            text = str(item).strip()
            if text:
                milestones.append(text[:240])
    if mode == "answer" and not answer:
        raise AgentError("Model returned an empty answer.")
    if mode == "act" and not milestones:
        milestones = ["Complete the requested task and verify the result."]
    return mode, answer, milestones


def decode_verify_text(raw: str) -> tuple[bool, list[str], str]:
    obj = json_object(raw)
    complete = obj.get("complete") is True
    missing: list[str] = []
    raw_items = obj.get("missing", [])
    if isinstance(raw_items, list):
        for item in raw_items[:16]:
            text = str(item).strip()
            if text:
                missing.append(text[:240])
    summary = str(obj.get("summary", "")).strip()[:1600]
    if complete and not summary:
        summary = "Done."
    if not complete and not missing:
        missing = ["Finish the remaining work and verify the result."]
    return complete, missing, summary


def fallback_act_milestones(task: str) -> list[str]:
    return [
        f"Research and gather what is needed for: {task}",
        f"Complete the requested work: {task}",
        "Verify the final result and finish any upload/delivery step.",
    ]
