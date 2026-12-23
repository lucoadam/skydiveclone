"""Safety controls: user abort (Esc Esc / mouse takeover) and approval gates."""

from __future__ import annotations

import re
import threading
import time
from typing import Any

import input_mac
from config import SAFETY_MODES
from mac_apps import restricted_identity


class AbortedError(Exception):
    """Raised when the user interrupts the agent."""


class TaskInterrupted(AbortedError):
    """A new user request preempted the current task between GUI actions."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class DeclinedError(Exception):
    """Raised when the user declines an action."""


class SafetyBlockedError(DeclinedError):
    """Raised when the frontmost app is one where automation is paused."""


SENSITIVE_PATTERN = re.compile(
    r"\b(send|submit|delete|remove|erase|format|buy|sell|order|trade|pay|payment|purchase|"
    r"checkout|transfer|wire|withdraw|confirm|publish|post|tweet|share|invite|log\s*out|"
    r"sign\s*out|quit|shutdown|restart)\b",
    re.IGNORECASE,
)

_CMD_NAMES = {"CMD", "COMMAND", "META", "SUPER"}


def _get(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def sensitive_reasons(action: dict) -> list[str]:
    """Return reasons a computer action should require explicit approval."""
    atype = str(action.get("type", "")).lower()
    if atype == "type":
        text = str(action.get("text", ""))
        found = sorted({m.group(0).lower() for m in SENSITIVE_PATTERN.finditer(text)})
        if found:
            return [f"types sensitive keyword(s): {', '.join(found)}"]
    if atype == "keypress":
        keys = {str(k).strip().upper() for k in (action.get("keys") or [])}
        if (keys & _CMD_NAMES) and "Q" in keys:
            return ["presses CMD+Q (quits the front app)"]
    return []


def summarize_action(action: dict) -> str:
    atype = str(action.get("type", "?"))
    if atype == "type":
        text = str(action.get("text", ""))
        if len(text) > 120:
            text = text[:117] + "..."
        return f'type "{text}"'
    if atype in ("open", "open_url"):
        return f"{atype} {action.get('text', '')}"
    if atype == "keypress":
        return "keypress " + "+".join(str(k) for k in (action.get("keys") or []))
    parts = [atype]
    for key in ("button", "x", "y", "scroll_x", "scroll_y"):
        if action.get(key) is not None:
            parts.append(f"{key}={action[key]}")
    return " ".join(parts)


class AbortController:
    """Watches global input so the human can always take control back.

    - Esc pressed twice quickly aborts.
    - Physical typing and mouse activity yield control. Model tasks in the bar can resume.
    - Ctrl+C aborts via ``skydive.py`` catching KeyboardInterrupt.
    """

    def __init__(self, mouse_takeover: bool = True) -> None:
        self._event = threading.Event()
        self.reason = ""
        self._last_esc = None
        self._esc_down = False
        self.keyboard_takeover = mouse_takeover
        self.paused = False
        self.can_pause = False
        self.reviewing = False
        self.terminal_review = False
        self.interrupt_check = None
        self._last_pos: tuple[float, float] | None = None
        self._last_pos_time = 0.0
        self._anchor: tuple[float, float] | None = None
        self._listeners: list[Any] = []
        self._started = False
        self.mouse_takeover = mouse_takeover
        self.ignore_rect: tuple[float, float, float, float] | None = None
        self._suppress_until = 0.0
        self._last_human = 0.0

    @property
    def aborted(self) -> bool:
        return self._event.is_set()

    def reset(self, grace: float = 0.0) -> None:
        self._event.clear()
        self.reason = ""
        self._last_esc = None
        self._esc_down = False
        self.paused = False
        self.can_pause = False
        self.reviewing = False
        self.terminal_review = False
        self._last_pos = None
        self._anchor = None
        if grace > 0:
            self._suppress_until = max(self._suppress_until, time.monotonic() + grace)

    def suppress(self, seconds: float) -> None:
        """Ignore mouse-based takeover triggers for a short period."""
        self._suppress_until = max(self._suppress_until, time.monotonic() + seconds)

    def _in_ignore_rect(self, x: float, y: float) -> bool:
        rect = self.ignore_rect
        return bool(rect) and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]

    def handle_key(self, *, escape=False, pressed=True, injected=False):
        """Only track physical activity and distinct Escape taps. Never retain keystrokes."""
        if injected:
            return
        if escape:
            if not pressed:
                self._esc_down = False
            elif not self._esc_down:
                self._esc_down = True
                now = time.monotonic()
                self._last_human = now
                if self._last_esc is not None and now - self._last_esc <= 1.0:
                    self.abort("Esc pressed twice")
                    self._last_esc = None
                else:
                    self._last_esc = now
        elif pressed:
            self._last_human = time.monotonic()
            if self.keyboard_takeover and not self.terminal_review:
                self.takeover("keyboard used by user")

    def handle_move(self, x: float, y: float, *, injected=None) -> None:
        """Takeover check for a real mouse move (synthetic moves are ignored)."""
        if injected:
            return
        now = time.monotonic()
        if injected is None and now - input_mac.LAST_SYNTHETIC < 0.30:
            return
        self._last_human = now
        if not self.mouse_takeover or self.reviewing:
            return
        if now < self._suppress_until:
            return
        if self._in_ignore_rect(x, y):
            self._anchor = None
            self._last_pos = None
            return
        if self._last_pos is None or now - self._last_pos_time > 0.35:
            self._anchor = (x, y)
        self._last_pos = (x, y)
        self._last_pos_time = now
        if self._anchor is None:
            self._anchor = (x, y)
        dx = x - self._anchor[0]
        dy = y - self._anchor[1]
        # Deliberate takeover must move ~30 px in one gesture; small jitter is ignored.
        if dx * dx + dy * dy >= 30 * 30:
            self.takeover("mouse moved by user")

    def handle_click(self, x: float, y: float, *, injected=None) -> None:
        """Takeover check for a real mouse click."""
        if injected:
            return
        now = time.monotonic()
        if injected is None and now - input_mac.LAST_SYNTHETIC < 0.30:
            return
        self._last_human = now
        if not self.mouse_takeover or now < self._suppress_until:
            return
        if self._in_ignore_rect(x, y):
            return
        self.takeover("mouse clicked by user")

    def human_active(self, window: float = 0.35) -> bool:
        """True while the human recently moved, clicked or typed on real hardware."""
        return self._last_human > 0.0 and time.monotonic() - self._last_human < float(window)

    def yield_to_user(self, window: float = 0.35, timeout: float = 2.0) -> None:
        """Let human hardware input win; pause if the human keeps controlling the Mac."""
        if self.reviewing:
            return
        deadline = time.monotonic() + max(0.0, float(timeout))
        while self.human_active(window):
            self.check()
            if time.monotonic() >= deadline:
                self.takeover("user actively using mouse or keyboard")
                self.check()
                return
            time.sleep(0.03)
        self.check()

    def takeover(self, reason):
        if not self._event.is_set():
            self.paused = self.can_pause
            self.reason = reason
            self._event.set()

    def abort(self, reason: str) -> None:
        if self.paused or not self._event.is_set():
            self.paused = False
            self.reason = reason
            self._event.set()

    def check(self) -> None:
        if self._event.is_set():
            raise AbortedError(self.reason or "aborted by user")
        if not self.paused and self.interrupt_check is not None:
            self.interrupt_check()

    def wait(self, seconds: float) -> bool:
        return self._event.wait(seconds)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            from pynput import keyboard, mouse
        except Exception as exc:  # pragma: no cover
            print(f"[warn] abort listener unavailable ({exc}). Use Ctrl+C to stop the agent.")
            return

        def on_press(key, injected=False):
            self.handle_key(escape=key == keyboard.Key.esc, injected=injected)

        def on_release(key, injected=False):
            if key == keyboard.Key.esc:
                self.handle_key(escape=True, pressed=False, injected=injected)

        def on_move(x, y, injected=None):
            self.handle_move(x, y, injected=injected)

        def on_click(x, y, button, pressed, injected=None):
            if pressed:
                self.handle_click(x, y, injected=injected)

        def on_scroll(x, y, dx, dy, injected=None):
            self.handle_click(x, y, injected=injected)

        try:
            kb = keyboard.Listener(on_press=on_press, on_release=on_release)
            self._listeners = [kb]
            if self.mouse_takeover:
                self._listeners.append(mouse.Listener(on_move=on_move, on_click=on_click, on_scroll=on_scroll))
            for listener in self._listeners:
                listener.daemon = True
                listener.start()
            # pynput's keyboard listener initializes Carbon/HIToolbox input-source
            # state on its thread during startup. Posting synthetic key events
            # (CGEventCreateKeyboardEvent) touches the same non-thread-safe TIS
            # API from the main thread and aborts the process if they overlap.
            # Wait for both listeners to become ready before any input runs.
            for listener in self._listeners:
                try:
                    listener.wait()
                except Exception:
                    pass
        except Exception as exc:
            print(f"[warn] could not start abort listeners ({exc}). Use Ctrl+C to stop the agent.")

    def stop(self) -> None:
        for listener in self._listeners:
            try:
                listener.stop()
            except Exception:
                pass
        self._listeners = []


_INPUT_ACTIONS = {
    "move",
    "click",
    "double_click",
    "drag",
    "scroll",
    "type",
    "keypress",
    "open",
    "open_url",
}
_ASSIST_NAV_KEYS = {"LEFT", "RIGHT", "UP", "DOWN", "TAB", "PAGEUP", "PAGEDOWN"}
_ASSIST_CMD_KEYS = {"F", "L", "T", "N", "A"}
_MODIFIER_NAMES = {
    "CMD": "CMD",
    "COMMAND": "CMD",
    "META": "CMD",
    "SUPER": "CMD",
    "CTRL": "CTRL",
    "CONTROL": "CTRL",
    "ALT": "ALT",
    "OPTION": "ALT",
    "OPT": "ALT",
    "SHIFT": "SHIFT",
}


def _key_names(keys) -> tuple[set[str], set[str]]:
    mods: set[str] = set()
    plain: set[str] = set()
    for raw in keys or []:
        name = str(raw).strip().upper()
        if name in _MODIFIER_NAMES:
            mods.add(_MODIFIER_NAMES[name])
        elif name:
            plain.add(name)
    return mods, plain


class SafetyGate:
    """Applies the agent safety mode before actions run.

    Modes mirror OpenSkydive:
      - ``review``: every desktop input action needs explicit approval (default in CLI).
      - ``assist``: scrolling, pointer moves, direct app launches and basic
        navigation keys run without review; clicks, drags, typing and other
        shortcuts need approval.
      - ``auto``: routine input runs without prompts. Checkpoints still require approval.
      - ``guide``: input actions are converted to visual marks and never posted.
      - ``legacy``: only sensitive typed keywords and CMD+Q need approval.

    Approval uses ``approver(detail) -> bool`` when provided (command bar mode),
    otherwise it prompts on the terminal.
    """

    def __init__(
        self,
        confirm_sensitive: bool = True,
        auto_approve: bool = False,
        approver=None,
        mode: str = "legacy",
        app_guard=None,
        controller=None,
    ) -> None:
        self.confirm_sensitive = confirm_sensitive
        self.auto_approve = auto_approve
        self.approver = approver
        self.mode = mode if mode in SAFETY_MODES else "review"
        # Optional callback returning (app_name, bundle_id) for the frontmost app.
        self.app_guard = app_guard
        self.controller = controller

    def check_app(self) -> None:
        """Pause automation while a sensitive foreground app is active."""
        if self.app_guard is None:
            return
        try:
            name, bundle = self.app_guard()
        except Exception as exc:
            raise SafetyBlockedError("Unable to verify the foreground app.") from exc
        identity = str(name or bundle or "")
        if not identity:
            raise SafetyBlockedError("Unable to verify the foreground app.")
        if restricted_identity(str(name or "")) or restricted_identity(str(bundle or "")):
            raise SafetyBlockedError(
                f"Skydive pauses in {identity or 'this app'}. Switch to another app to continue."
            )

    def needs_review(self, action: dict, direct: bool = False) -> bool:
        atype = str(action.get("type", "")).lower()
        if self.mode == "legacy":
            return bool(self.confirm_sensitive and sensitive_reasons(action))
        if self.mode in ("guide", "auto"):
            return False
        if atype not in _INPUT_ACTIONS:
            return False
        if self.mode == "review":
            return True
        # assist
        if atype in ("scroll", "move"):
            return False
        if atype in ("open", "open_url"):
            return not direct
        if atype == "keypress":
            mods, plain = _key_names(action.get("keys"))
            if mods == {"CMD"} and plain and plain <= _ASSIST_CMD_KEYS:
                return False
            if mods:
                return True
            return not plain <= _ASSIST_NAV_KEYS
        return True  # click, double_click, drag, type

    def _ask(self, detail, prompt):
        if self.controller:
            self.controller.reviewing = True
            self.controller.terminal_review = self.approver is None
        try:
            if self.approver:
                return self.approver(detail)
            return input(prompt).strip().lower() in ("y", "yes")
        except (EOFError, KeyboardInterrupt) as exc:
            raise DeclinedError("no answer") from exc
        finally:
            if self.controller:
                self.controller.reviewing = False
                self.controller.terminal_review = False
                self.controller.check()

    def review(self, action: dict, direct: bool = False, *, checkpoint: str = "") -> None:
        if checkpoint:
            reasons = [checkpoint]
        elif self.auto_approve:
            return
        elif self.mode == "legacy":
            if not self.confirm_sensitive:
                return
            reasons = sensitive_reasons(action)
            if not reasons:
                return
        else:
            if not self.needs_review(action, direct=direct):
                return
            reasons = sensitive_reasons(action) if self.confirm_sensitive else []
            if not reasons:
                reasons = [
                    "review mode: every input action needs approval"
                    if self.mode == "review"
                    else "Assist mode: this action needs approval"
                ]
        summary = "type [content hidden]" if checkpoint and action["type"] == "type" else summarize_action(action)
        print("\n🛡  Checking this action for safety:")
        print("⚠  Action needs approval:")
        for reason in reasons:
            print(f"   · {reason}")
        print(f"   action: {summary}")
        detail = f"{reasons[0]} — {summary}"
        if not self._ask(detail, "   Approve? [y/N] "):
            raise DeclinedError(f"user declined: {summary}")

    def approve_safety_checks(self, checks: list[Any]) -> None:
        if self.auto_approve:
            return
        print("\n🛡  Checking this action for safety:")
        print("⚠  OpenAI flagged this screen with a safety check:")
        parts: list[str] = []
        for check in checks:
            message = _get(check, "message") or "no details"
            code = _get(check, "code") or "unknown"
            print(f"   · {message} [{code}]")
            parts.append(str(message))
        if not self._ask("Safety check: " + "; ".join(parts), "   Approve and continue? [y/N] "):
            raise DeclinedError("safety check not approved")
