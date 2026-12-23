"""Per-task runtime: 3-tier memory, task queue, reflection, interrupts and workers."""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote

from memory_store import (
    LongTermMemory,
    RollingTrajectory,
    Scratchpad,
    default_state_dir,
)
from safety import TaskInterrupted
from state_diff import (
    compare_controls,
    compare_images,
    controls_snapshot,
    fingerprint_data_url,
    image_fingerprint,
)
from task_queue import DONE, BLOCKED, IN_PROGRESS, TaskQueue

_CURRENT: ContextVar["AgentRuntime | None"] = ContextVar("agent_runtime", default=None)


class PerceptionWorker:
    """Thread 1: periodic screen capture while the orchestrator/GUI threads work."""

    def __init__(self, snapshot_fn, interval: float = 0.8, on_fingerprint=None) -> None:
        self._snapshot_fn = snapshot_fn
        self.interval = max(0.2, float(interval))
        self._on_fingerprint = on_fingerprint
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.latest_fingerprint: bytes | None = None
        self.updated_at = 0.0
        self.frames = 0
        self.errors = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="skydive-perception", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                image = self._snapshot_fn()
                fingerprint = image_fingerprint(image)
                if fingerprint is not None:
                    with self._lock:
                        self.latest_fingerprint = fingerprint
                        self.updated_at = time.monotonic()
                        self.frames += 1
                    if self._on_fingerprint is not None:
                        self._on_fingerprint(fingerprint)
            except Exception:
                with self._lock:
                    self.errors += 1
            self._stop.wait(max(0.05, self.interval - (time.monotonic() - started)))

    def stop(self, timeout: float = 1.5) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def latest(self) -> dict:
        with self._lock:
            return {
                "fingerprint": self.latest_fingerprint,
                "updated_at": self.updated_at,
                "frames": self.frames,
                "errors": self.errors,
            }


def current_runtime() -> "AgentRuntime | None":
    return _CURRENT.get()


def _profile_for(settings) -> str:
    env = os.environ.get("SKYDIVE_PROFILE", "").strip()
    if env:
        return env[:80]
    if settings is None:
        return "default"
    if getattr(settings, "background", False):
        if getattr(settings, "background_app", ""):
            return "app-" + quote(str(settings.background_app).casefold(), safe="")
        return "browser"
    return "desktop"


def action_summary(action: dict) -> str:
    kind = str(action.get("type", "?")).lower()
    if kind == "type":
        return "type text"
    if kind == "keypress":
        return "keypress " + "+".join(str(k) for k in (action.get("keys") or []))
    if kind in ("open", "open_url"):
        return f"{kind} {str(action.get('text', ''))[:80]}"
    if kind == "scroll":
        return f"scroll dx={action.get('scroll_x', 0)} dy={action.get('scroll_y', 0)}"
    if kind in ("click", "double_click", "move"):
        return f"{kind} ({action.get('x', '?')}, {action.get('y', '?')})"
    if kind == "drag":
        path = action.get("path") or []
        return f"drag {len(path)} points"
    return kind


class AgentRuntime:
    """Coordinates short-term trajectory, scratchpad, long-term memory and task state."""

    def __init__(self, settings=None) -> None:
        self.settings = settings
        self.profile = _profile_for(settings)
        enabled = bool(getattr(settings, "memory", True)) if settings is not None else True
        self.enabled = enabled
        state_dir = default_state_dir()
        self.scratchpad = Scratchpad(
            state_dir / f"scratchpad-{quote(self.profile, safe='')}.json",
            enabled=enabled,
        )
        self.longterm = LongTermMemory(profile=self.profile)
        self.trajectory = RollingTrajectory()
        self.queue = TaskQueue()
        self.task = ""
        self.longterm_context = ""
        self.reflection_feedback = ""
        self.unchanged_count = 0
        self._pending_action: dict | None = None
        self._lock = threading.RLock()
        self._interrupts: deque[str] = deque()
        self._suspended: list[dict] = []
        self._cancel_requested = False
        self._futures: list = []
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="skydive-worker")
        self._closed = False
        self.perception_fingerprint: bytes | None = None
        self.perception_updated_at = 0.0

    def perception_update(self, fingerprint: bytes) -> None:
        with self._lock:
            self.perception_fingerprint = fingerprint
            self.perception_updated_at = time.monotonic()

    # -- context -------------------------------------------------------
    @contextmanager
    def active(self):
        token = _CURRENT.set(self)
        try:
            yield self
        finally:
            _CURRENT.reset(token)

    # -- task lifecycle ------------------------------------------------
    def begin_task(self, task: str, *, milestones: list[str] | None = None) -> None:
        with self._lock:
            self.task = str(task or "")
            self.trajectory.clear()
            self.scratchpad.reset(self.task)
            self.queue.reset([])
            self.unchanged_count = 0
            self.reflection_feedback = ""
            self._pending_action = None
            self._cancel_requested = False
            self._interrupts.clear()
            self.longterm_context = (
                self.longterm.render_context(self.task) if self.enabled else ""
            )
            if milestones:
                self.set_milestones(milestones)

    def set_milestones(self, milestones: list[str]) -> None:
        with self._lock:
            self.queue.reset(list(milestones or []))
            current = self.queue.start()
            if current is not None:
                self.scratchpad.append_log("task_start", current.title)

    def verification_failed(self, missing: list[str]) -> None:
        note = "; ".join(str(x) for x in missing if str(x).strip()) or "Task incomplete."
        with self._lock:
            self.queue.block_current(note)
            self.scratchpad.write("verification_missing", note)
            self.scratchpad.append_log("verification_failed", note)
            self.reflection_feedback = note

    def verification_passed(self) -> None:
        with self._lock:
            self.queue.mark_all_done()

    def complete_task(self, summary: str = "") -> None:
        with self._lock:
            self.queue.mark_all_done()
            if summary:
                self.scratchpad.write("task_result", summary[:800])
            self.scratchpad.append_log("task_complete", summary[:200])
        self.record_summary(self.task, summary)

    def cancel_task(self, reason: str = "") -> None:
        with self._lock:
            self._cancel_requested = True
            self.queue.cancel_all(reason)
            self.scratchpad.append_log("task_cancelled", reason[:200])

    def record_summary(self, task: str, result: str):
        """Persist a task summary off the GUI thread via the worker pool."""
        if not self.enabled or not task or not result or not self.longterm.available:
            return None
        return self.submit(self.longterm.record_summary, task, result)

    # -- action reflection / state diffs -------------------------------
    def begin_action(self, action: dict, observer=None) -> None:
        before_pixels = None
        before_controls = None
        if observer is not None:
            frame = getattr(observer, "frame", None)
            if frame is not None and hasattr(frame, "convert"):
                before_pixels = image_fingerprint(frame)
            previous = getattr(observer, "previous", None)
            if previous is not None:
                before_controls = controls_snapshot(previous)
        with self._lock:
            self._pending_action = {
                "action": dict(action),
                "description": action_summary(action),
                "before_pixels": before_pixels,
                "before_controls": before_controls,
            }

    def set_action_result(self, description: str) -> None:
        with self._lock:
            if self._pending_action is not None:
                self._pending_action["description"] = str(description)[:400]

    def cancel_action(self) -> None:
        with self._lock:
            self._pending_action = None

    def record_action_error(self, action: dict, error: str) -> None:
        """Log a failed action to the trajectory and scratchpad."""
        label = action_summary(action)
        message = f"error: {error}"[:300]
        with self._lock:
            self.trajectory.add_step(label, message, changed=None, summary="action failed")
            self.scratchpad.append_log("action_error", f"{label}: {message}")
            self.scratchpad.write("last_error", f"{label}: {message}")

    def finish_action(self, shot=None, observer=None) -> dict | None:
        with self._lock:
            pending = self._pending_action
            self._pending_action = None
        if pending is None:
            return None
        after_pixels = None
        after_controls = None
        image_url = getattr(shot, "image_url", "") if shot is not None else ""
        if image_url:
            after_pixels = fingerprint_data_url(image_url)
        if after_pixels is None and observer is not None:
            frame = getattr(observer, "frame", None)
            if frame is not None and hasattr(frame, "convert"):
                after_pixels = image_fingerprint(frame)
        if observer is not None:
            previous = getattr(observer, "previous", None)
            if previous is not None:
                after_controls = controls_snapshot(previous)

        pixel_changed, pixel_summary = compare_images(
            pending.get("before_pixels"), after_pixels
        )
        controls_changed, controls_summary = compare_controls(
            pending.get("before_controls"), after_controls
        )
        if pixel_changed is True or controls_changed is True:
            changed: bool | None = True
        elif pixel_changed is False or controls_changed is False:
            changed = False
        else:
            changed = None
        summaries = []
        if pixel_changed is not None:
            summaries.append(pixel_summary)
        if controls_changed is not None:
            summaries.append(controls_summary)
        summary = "; ".join(summaries) or "state unavailable"
        description = str(pending.get("description") or "action")
        action_text = action_summary(pending.get("action") or {})
        result = {"changed": changed, "summary": summary, "description": description}
        with self._lock:
            self.trajectory.add_step(
                action_text,
                description,
                changed=changed,
                summary=summary,
            )
            if shot is not None:
                self.trajectory.add_frame(shot, after_pixels)
            if changed is False:
                self.unchanged_count += 1
                if self.unchanged_count >= 2:
                    note = (
                        f"No visible change after {self.unchanged_count} attempts "
                        f"({description}). Recorded in notes: try an alternative path "
                        "(keyboard shortcut, menu path, or re-check the target)."
                    )
                    self.scratchpad.write("failure", note)
                    self.scratchpad.append_log("no_visible_change", description)
                    self.queue.block_current(note)
                    self.reflection_feedback = note
            elif changed is True:
                self.unchanged_count = 0
                current = self.queue.current()
                if current is not None and current.status == BLOCKED:
                    self.queue.resume_blocked()
                self.reflection_feedback = ""
        return result

    # -- prompt context ------------------------------------------------
    def system_context(self, max_chars: int = 4200) -> str:
        if not self.enabled:
            return ""
        with self._lock:
            sections: list[str] = []
            if self.longterm_context:
                sections.append(self.longterm_context)
            sections.append(self.trajectory.render())
            sections.append(self.scratchpad.render())
            if self.queue.items():
                sections.append("Priority task queue:\n" + self.queue.render())
            if self.reflection_feedback:
                sections.append("Reflection feedback: " + self.reflection_feedback)
            text = "\n\n".join(section for section in sections if section)
        if len(text) > max_chars:
            text = text[: max_chars - 1] + "…"
        return text

    # -- task queue / preemption --------------------------------------
    def suspend(self) -> dict:
        """Save the current task so a preempting request can resume it later."""
        with self._lock:
            snapshot = {
                "task": self.task,
                "queue": self.queue.snapshot(),
                "scratchpad_notes": dict(self.scratchpad.notes),
                "scratchpad_log": list(self.scratchpad.log),
                "longterm_context": self.longterm_context,
                "unchanged_count": self.unchanged_count,
            }
            self._suspended.append(snapshot)
            return snapshot

    def resume_suspended(self) -> dict | None:
        with self._lock:
            if not self._suspended:
                return None
            snapshot = self._suspended.pop()
            self.task = snapshot["task"]
            self.queue.restore(snapshot["queue"], current_task=self.task)
            self.scratchpad.notes = dict(snapshot["scratchpad_notes"])
            self.scratchpad.log = deque(snapshot["scratchpad_log"], maxlen=20)
            self.scratchpad.task = self.task
            self.longterm_context = snapshot.get("longterm_context", "")
            self.unchanged_count = snapshot.get("unchanged_count", 0)
            self.reflection_feedback = ""
            return snapshot

    def has_suspended(self) -> bool:
        with self._lock:
            return bool(self._suspended)

    # -- interruption --------------------------------------------------
    def request_interrupt(self, message: str) -> None:
        text = str(message).strip()
        if not text:
            return
        with self._lock:
            self._interrupts.append(text)

    def check_interrupt(self) -> None:
        with self._lock:
            if self._interrupts:
                raise TaskInterrupted(self._interrupts[0])

    def pop_interrupt(self) -> str | None:
        with self._lock:
            return self._interrupts.popleft() if self._interrupts else None

    def clear_interrupts(self) -> None:
        with self._lock:
            self._interrupts.clear()

    @property
    def cancel_requested(self) -> bool:
        with self._lock:
            return self._cancel_requested

    # -- worker pool ---------------------------------------------------
    def submit(self, fn, *args, on_done=None, **kwargs):
        if self._closed:
            return None

        def run():
            try:
                result = fn(*args, **kwargs)
                if on_done is not None:
                    on_done(result)
                return result
            except Exception as exc:
                self.scratchpad.append_log("worker_error", f"{type(exc).__name__}: {exc}")
                return None

        future = self._pool.submit(run)
        self._futures.append(future)
        return future

    def wait_workers(self, timeout: float | None = None) -> None:
        futures = list(self._futures)
        deadline = None if timeout is None else time.monotonic() + timeout
        for future in futures:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                future.result(timeout=remaining)
            except Exception:
                pass
        self._futures = [f for f in self._futures if not f.done()]

    def close(self) -> None:
        if self._closed:
            return
        self.wait_workers(timeout=1.5)
        self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=False)
