"""Agent runner for the WebRTC H.264 live pipeline.

The remote peer receives the H.264 screen stream, Opus audio and frame telemetry
on one WebRTC connection, and sends computer actions back over pre-negotiated
data channel 0. This runner executes them through the normal safety-gated
Executor and posts confirmation/result messages on the same channel.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from action_guard import StaleAction
from agent import tool_args_to_action
from errors import AgentError
from safety import AbortedError, DeclinedError
from ui_state import after_action
from webrtc_transport import WebRTCSession
from workflow import context_prefix

_INPUT_TYPES = {
    "click",
    "double_click",
    "drag",
    "scroll",
    "type",
    "keypress",
    "move",
    "open",
    "open_url",
}


class WebRTCAgent:
    """Persistent WebRTC live runner compatible with ``run(task) -> str``."""

    def __init__(
        self,
        settings,
        capture,
        executor,
        safety=None,
        abort=None,
        overlay=None,
        on_status=None,
        signal=None,
    ) -> None:
        self.settings = settings
        self.capture = capture
        self.executor = executor
        self.safety = safety
        self.abort = abort
        self.overlay = overlay
        self.on_status = on_status
        self.session = WebRTCSession(
            settings,
            capture,
            signal=signal,
            overlay=overlay,
            on_status=self._session_status,
        )
        # Build the offer, gather ICE and reserve the ticket before the user
        # submits a prompt.
        self.session.prewarm()
        self._closed = False

    def _session_status(self, text: str) -> None:
        print(f"  [webrtc] {text}")

    def _emit(self, kind: str, text: str) -> None:
        print(f"  [webrtc] {text}")
        if self.on_status is not None:
            self.on_status(kind, text)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.session.close()

    def _parse_action(self, message: dict) -> dict:
        action_field = message.get("action")
        if isinstance(action_field, str):
            raw = {"action": action_field}
            for key, value in message.items():
                if key not in ("type", "id", "call_id", "message", "action"):
                    raw.setdefault(key, value)
        elif isinstance(action_field, dict):
            raw = action_field
        else:
            raw = (
                message.get("args")
                or message.get("input")
                or message.get("arguments")
                or action_field
            )
        if raw is None and message.get("name") in ("computer", "computer_use"):
            raw = message.get("arguments") or message.get("input") or {}
        if isinstance(raw, str):
            raw = {"action": raw}
        if not isinstance(raw, dict):
            raise AgentError("WebRTC action message has no action object")
        if "type" in raw and "action" not in raw:
            return dict(raw)
        if "action" not in raw and any(
            key in raw for key in ("x", "y", "text", "keys", "path", "seconds")
        ):
            # Some peers omit the outer action discriminant for direct arguments.
            kind = str(message.get("action_type") or message.get("name") or "")
            if kind == "computer":
                kind = str(raw.pop("type", "") or raw.pop("kind", ""))
            if kind:
                raw = {"action": kind, **raw}
        return tool_args_to_action(
            raw, self.capture.point_width, self.capture.point_height
        )

    def _execute(self, message: dict) -> tuple[Any, str]:
        act = self._parse_action(message)
        kind = str(act.get("type", "")).lower()
        if kind == "wait":
            seconds = float(act.get("seconds", 1) or 1)
            self.abort.wait(seconds) if self.abort else time.sleep(seconds)
            return act, f"wait {seconds:g}s"
        if kind == "screenshot":
            self.capture.screenshot("points")
            return act, "screenshot"
        # A fresh observation anchors target validation before the action.
        self.capture.screenshot("points")
        desc = self.executor.perform(act)
        if kind in _INPUT_TYPES:
            after_action(
                self.capture, self.settings, self.abort, self.overlay, "points"
            )
        return act, desc

    def run(self, task: str) -> str:
        self.abort.check()
        self._emit("thinking", "WebRTC H.264 connecting…")
        try:
            session_id = self.session.connect(timeout=max(5.0, self.settings.webrtc_timeout + 5.0))
        except Exception as exc:
            raise AgentError(f"WebRTC connection failed: {exc}") from exc
        self._emit("thinking", "WebRTC live · H.264 video · Opus audio · channel 0")
        task_id = uuid.uuid4().hex
        self.session.send_json(
            {
                "type": "user_task",
                "id": task_id,
                "task": task,
                "context": context_prefix(),
                "screen": {
                    "width": self.capture.point_width,
                    "height": self.capture.point_height,
                },
                "capabilities": {
                    "video": "H264",
                    "audio": "Opus",
                    "channel": 0,
                    "session_id": session_id,
                },
            }
        )
        steps = 0
        last_message = time.monotonic()
        deadline_seconds = max(120.0, float(self.settings.max_steps) * 15.0)
        while True:
            self.abort.check()
            message = self.session.next_event(timeout=0.1)
            if message is None:
                if time.monotonic() - last_message > deadline_seconds:
                    raise AgentError("WebRTC remote peer did not respond in time.")
                continue
            last_message = time.monotonic()
            etype = str(message.get("type", "")).lower()
            if etype == "_transport_error":
                raise AgentError(str(message.get("message") or "WebRTC connection failed"))
            if etype in ("_transport_warning", "_prewarm_error"):
                continue
            if etype == "ping":
                self.session.send_json(
                    {"type": "pong", "id": message.get("id"), "monotonic": time.monotonic()}
                )
                continue
            if etype == "wait":
                seconds = max(0.0, min(10.0, float(message.get("seconds", 1) or 1)))
                if self.abort:
                    self.abort.wait(seconds)
                else:
                    time.sleep(seconds)
                continue
            if etype == "cancel":
                raise AbortedError(str(message.get("message") or "cancelled by remote"))
            if etype == "error":
                raise AgentError(str(message.get("message") or "remote error"))
            if etype in ("final", "done", "assistant_final", "answer"):
                text = str(message.get("text") or message.get("answer") or "").strip()
                return text or "Done."
            if etype in ("observe", "screenshot"):
                shot = self.capture.screenshot("points")
                self.session.send_json(
                    {
                        "type": "observation",
                        "id": message.get("id"),
                        "context": shot.context,
                        "width": shot.width,
                        "height": shot.height,
                    }
                )
                continue
            if etype not in ("action", "computer", "tool_call", "tool_use"):
                continue
            steps += 1
            if steps > self.settings.max_steps:
                raise AgentError("WebRTC action limit reached.")
            action_id = message.get("id") or message.get("call_id") or str(steps)
            try:
                action, desc = self._execute(message)
            except (AbortedError, DeclinedError):
                raise
            except Exception as exc:
                self.session.note_action(action_id, etype, False, str(exc))
                try:
                    self.session.send_json(
                        {
                            "type": "result",
                            "id": action_id,
                            "ok": False,
                            "error": str(exc),
                        }
                    )
                except Exception:
                    pass
                self._emit("acting", f"WebRTC action failed: {exc}")
                continue
            self.session.note_action(action_id, action.get("type"), True, desc)
            self.session.send_json(
                {
                    "type": "result",
                    "id": action_id,
                    "ok": True,
                    "result": desc,
                    "telemetry": self.session.telemetry.snapshot(),
                }
            )
            self._emit("acting", desc)
