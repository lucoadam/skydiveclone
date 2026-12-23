"""Low-level macOS mouse and keyboard control via Quartz CGEvent.

All coordinates are in display points with origin at the top-left of the
primary display, which is exactly what CGEvent expects.
"""

from __future__ import annotations

import time
from typing import Callable, Iterable, Sequence

import Quartz

# Timestamp of the last synthetic event we posted. Safety code uses it to tell
# our own cursor/keyboard activity apart from the human taking over.
LAST_SYNTHETIC: float = 0.0

_SOURCE = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)


def _touch() -> None:
    global LAST_SYNTHETIC
    LAST_SYNTHETIC = time.monotonic()


def current_position() -> tuple[float, float]:
    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return float(loc.x), float(loc.y)


# Modifier names the model may emit -> CGEvent flags and virtual keycodes.
_MODIFIER_FLAGS = {
    "CMD": Quartz.kCGEventFlagMaskCommand,
    "COMMAND": Quartz.kCGEventFlagMaskCommand,
    "META": Quartz.kCGEventFlagMaskCommand,
    "SUPER": Quartz.kCGEventFlagMaskCommand,
    "SHIFT": Quartz.kCGEventFlagMaskShift,
    "ALT": Quartz.kCGEventFlagMaskAlternate,
    "OPTION": Quartz.kCGEventFlagMaskAlternate,
    "OPT": Quartz.kCGEventFlagMaskAlternate,
    "CTRL": Quartz.kCGEventFlagMaskControl,
    "CONTROL": Quartz.kCGEventFlagMaskControl,
}

_MODIFIER_KEYCODES = {
    "CMD": 55,
    "COMMAND": 55,
    "META": 55,
    "SUPER": 55,
    "SHIFT": 56,
    "ALT": 58,
    "OPTION": 58,
    "OPT": 58,
    "CTRL": 59,
    "CONTROL": 59,
}

# macOS virtual keycodes (ANSI). Letters are stored uppercase.
KEYCODES: dict[str, int] = {
    "A": 0, "S": 1, "D": 2, "F": 3, "H": 4, "G": 5, "Z": 6, "X": 7, "C": 8, "V": 9,
    "B": 11, "Q": 12, "W": 13, "E": 14, "R": 15, "Y": 16, "T": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26,
    "-": 27, "8": 28, "0": 29, "]": 30, "O": 31, "U": 32, "[": 33, "I": 34, "P": 35,
    "RETURN": 36, "ENTER": 36, "L": 37, "J": 38, "'": 39, "K": 40, ";": 41, "\\": 42,
    ",": 43, "/": 44, "N": 45, "M": 46, ".": 47, "TAB": 48, "SPACE": 49, "`": 50,
    "BACKSPACE": 51, "ESC": 53, "ESCAPE": 53, "CAPSLOCK": 57, "CAPS_LOCK": 57,
    "F1": 122, "F2": 120, "F3": 99, "F4": 118, "F5": 96, "F6": 97, "F7": 98, "F8": 100,
    "F9": 101, "F10": 109, "F11": 103, "F12": 111,
    "HOME": 115, "PAGEUP": 116, "PGUP": 116, "FORWARDDELETE": 117, "DEL": 117,
    "DELETE": 117, "END": 119, "PAGEDOWN": 121, "PGDN": 121,
    "LEFT": 123, "ARROWLEFT": 123, "RIGHT": 124, "ARROWRIGHT": 124,
    "DOWN": 125, "ARROWDOWN": 125, "UP": 126, "ARROWUP": 126,
}

_BUTTON_EVENTS = {
    "left": (
        Quartz.kCGEventLeftMouseDown,
        Quartz.kCGEventLeftMouseUp,
        Quartz.kCGEventLeftMouseDragged,
        Quartz.kCGMouseButtonLeft,
    ),
    "right": (
        Quartz.kCGEventRightMouseDown,
        Quartz.kCGEventRightMouseUp,
        Quartz.kCGEventRightMouseDragged,
        Quartz.kCGMouseButtonRight,
    ),
    "middle": (
        Quartz.kCGEventOtherMouseDown,
        Quartz.kCGEventOtherMouseUp,
        Quartz.kCGEventOtherMouseDragged,
        Quartz.kCGMouseButtonCenter,
    ),
}

_BUTTON_ALIASES = {"wheel": "middle", "back": "left", "forward": "left"}


def _norm_key(name: str) -> str:
    k = str(name).strip()
    if len(k) == 1:
        return k.upper() if k.isalpha() else k
    return k.replace("_", "").replace(" ", "").replace("-", "").upper()


def _flags_for(keys: Iterable[str] | None) -> int:
    flags = 0
    for key in keys or []:
        flags |= _MODIFIER_FLAGS.get(str(key).strip().upper(), 0)
    return flags


def _is_modifier(name: str) -> bool:
    return str(name).strip().upper() in _MODIFIER_FLAGS


class MacInput:
    """Synthetic mouse and keyboard input with Skydive-style pacing."""

    # Move before the last target check so a slow cursor animation does not create
    # a gap between validation and button-down.
    approach_before_validation = True

    def __init__(
        self,
        *,
        move_duration: float = 0.28,
        type_delay: float = 0.008,
        click_hold: float = 0.04,
        type_mode: str = "unicode",
        abort_check: Callable[[], None] | None = None,
    ) -> None:
        self.move_duration = float(move_duration)
        self.type_delay = float(type_delay)
        self.click_hold = float(click_hold)
        self.type_mode = type_mode
        self.abort_check = abort_check or (lambda: None)

    @staticmethod
    def open_app(name: str, path: str | None = None) -> str:
        from mac_apps import open_app

        return open_app(name, path)

    @staticmethod
    def open_url(url: str) -> str:
        from mac_apps import open_url

        return open_url(url)

    # -- event posting -------------------------------------------------
    def _post(self, event) -> None:
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        _touch()

    def _post_mouse(self, evt_type, x: float, y: float, button, *, flags: int = 0, click_state: int | None = None) -> None:
        ev = Quartz.CGEventCreateMouseEvent(_SOURCE, evt_type, (float(x), float(y)), button)
        if flags:
            Quartz.CGEventSetFlags(ev, flags)
        if click_state is not None:
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, click_state)
        self._post(ev)

    def _post_key(self, keycode: int, down: bool, flags: int = 0) -> None:
        ev = Quartz.CGEventCreateKeyboardEvent(_SOURCE, int(keycode), bool(down))
        # CGEventCreateKeyboardEvent leaves 0x20000000 set in flags; text fields
        # ignore such unmodified key events. Always overwrite flags (even with 0).
        Quartz.CGEventSetFlags(ev, int(flags))
        self._post(ev)

    def _post_scroll(self, wheel_x: int, wheel_y: int, flags: int = 0) -> None:
        ev = Quartz.CGEventCreateScrollWheelEvent(
            _SOURCE, Quartz.kCGScrollEventUnitPixel, 2, int(wheel_y), int(wheel_x)
        )
        if flags:
            Quartz.CGEventSetFlags(ev, flags)
        self._post(ev)

    # -- pacing helper -------------------------------------------------
    def _sleep(self, seconds: float) -> None:
        """Sleep in small slices while staying responsive to abort."""
        if seconds <= 0:
            return
        end = time.monotonic() + seconds
        while True:
            self.abort_check()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.03))

    # -- mouse ---------------------------------------------------------
    def move(self, x: float, y: float, duration: float | None = None) -> None:
        self.abort_check()
        duration = self.move_duration if duration is None else float(duration)
        sx, sy = current_position()
        dx, dy = float(x) - sx, float(y) - sy
        dist = (dx * dx + dy * dy) ** 0.5
        if duration <= 0 or dist < 1.5:
            self._post_mouse(Quartz.kCGEventMouseMoved, x, y, Quartz.kCGMouseButtonLeft)
            return
        steps = max(6, int(duration / 0.012))
        interval = duration / steps
        t0 = time.monotonic()
        for i in range(1, steps + 1):
            self.abort_check()
            t = i / steps
            eased = 1 - (1 - t) ** 3  # ease-out cubic
            self._post_mouse(
                Quartz.kCGEventMouseMoved,
                sx + dx * eased,
                sy + dy * eased,
                Quartz.kCGMouseButtonLeft,
            )
            wait = t0 + i * interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)

    def click(self, x: float, y: float, button: str = "left", count: int = 1, keys: Sequence[str] | None = None) -> None:
        self.move(x, y)
        name = str(button).lower()
        name = _BUTTON_ALIASES.get(name, name)
        if name not in _BUTTON_EVENTS:
            name = "left"
        down, up, _drag, cg_button = _BUTTON_EVENTS[name]
        flags = _flags_for(keys)
        for i in range(1, max(1, int(count)) + 1):
            self.abort_check()
            self._post_mouse(down, x, y, cg_button, flags=flags, click_state=i)
            try:
                time.sleep(self.click_hold)
            finally:
                self._post_mouse(up, x, y, cg_button, flags=flags, click_state=i)
            if i < count:
                time.sleep(0.06)

    def drag(self, path: Sequence[tuple[float, float]], keys: Sequence[str] | None = None) -> None:
        points = [(float(px), float(py)) for px, py in path]
        if not points:
            return
        if len(points) == 1:
            self.click(points[0][0], points[0][1], keys=keys)
            return
        x0, y0 = points[0]
        self.move(x0, y0)
        flags = _flags_for(keys)
        down, up, drag_evt, cg_button = _BUTTON_EVENTS["left"]
        self.abort_check()
        self._post_mouse(down, x0, y0, cg_button, flags=flags)
        cx, cy = last_x, last_y = x0, y0
        try:
            time.sleep(self.click_hold)
            for nx, ny in points[1:]:
                seg = max(2, min(40, int(((nx - cx) ** 2 + (ny - cy) ** 2) ** 0.5 / 12)))
                for i in range(1, seg + 1):
                    self.abort_check()
                    t = i / seg
                    last_x, last_y = cx + (nx - cx) * t, cy + (ny - cy) * t
                    self._post_mouse(
                        drag_evt,
                        last_x,
                        last_y,
                        cg_button,
                        flags=flags,
                    )
                    time.sleep(0.008)
                cx, cy = nx, ny
        finally:
            # Always release the button so the desktop can never get stuck dragging.
            self._post_mouse(up, last_x, last_y, cg_button, flags=flags)

    def scroll(self, x: float, y: float, scroll_x: float, scroll_y: float, keys: Sequence[str] | None = None) -> None:
        self.move(x, y, duration=min(self.move_duration, 0.15))
        flags = _flags_for(keys)
        # API convention: positive scroll_y scrolls down, positive scroll_x scrolls right.
        # macOS wheel deltas are inverted vertically; horizontal matches.
        wx = int(round(float(scroll_x)))
        wy = -int(round(float(scroll_y)))
        if wx == 0 and wy == 0:
            return
        steps = 1 if max(abs(wx), abs(wy)) <= 30 else 8
        prev_x = prev_y = 0
        for i in range(1, steps + 1):
            self.abort_check()
            cur_x = round(wx * i / steps)
            cur_y = round(wy * i / steps)
            dx, dy = int(cur_x - prev_x), int(cur_y - prev_y)
            prev_x, prev_y = cur_x, cur_y
            if dx or dy:
                self._post_scroll(dx, dy, flags)
            if steps > 1:
                time.sleep(0.012)

    # -- keyboard ------------------------------------------------------
    def keypress(self, keys: Sequence[str]) -> None:
        self.abort_check()
        raw = [str(k).strip() for k in keys if str(k).strip()]
        if not raw:
            return
        flags = _flags_for(raw)
        plain = [k for k in raw if not _is_modifier(k)]
        if not plain:
            # Pure modifier(s): tap them down and up.
            current = 0
            for k in raw:
                code = _MODIFIER_KEYCODES.get(k.upper())
                if code is None:
                    continue
                current |= _MODIFIER_FLAGS.get(k.upper(), 0)
                self._post_key(code, True, current)
            for k in reversed(raw):
                code = _MODIFIER_KEYCODES.get(k.upper())
                if code is None:
                    continue
                current &= ~_MODIFIER_FLAGS.get(k.upper(), 0)
                self._post_key(code, False, current)
            return

        for k in plain:
            self.abort_check()
            norm = _norm_key(k)
            keycode = KEYCODES.get(norm)
            if keycode is None:
                if len(k) == 1:
                    self.type_text(k)
                    continue
                raise ValueError(f"Unsupported key: {k!r}")
            self._post_key(keycode, True, flags)
            try:
                time.sleep(0.012 if self.type_delay == 0 else min(0.02, self.type_delay * 2))
            finally:
                self._post_key(keycode, False, flags)
            if self.type_delay:
                time.sleep(self.type_delay)

    def _post_unicode(self, chunk: str) -> None:
        units = len(chunk.encode("utf-16-le")) // 2
        down = Quartz.CGEventCreateKeyboardEvent(_SOURCE, 0, True)
        Quartz.CGEventSetFlags(down, 0)
        Quartz.CGEventKeyboardSetUnicodeString(down, units, chunk)
        self._post(down)
        up = Quartz.CGEventCreateKeyboardEvent(_SOURCE, 0, False)
        Quartz.CGEventSetFlags(up, 0)
        Quartz.CGEventKeyboardSetUnicodeString(up, units, chunk)
        self._post(up)

    def type_text(self, text: str) -> None:
        if not text:
            return
        self.abort_check()
        if self.type_mode in ("auto", "accessibility"):
            from typing_mac import focused_insert

            if focused_insert(text):
                return
            if self.type_mode == "accessibility":
                from safety import SafetyBlockedError

                raise SafetyBlockedError("Focused control does not support Accessibility text insertion.")
        if self.type_mode in ("auto", "clipboard"):
            self._type_via_clipboard(text)
            return
        # A single key event per Unicode scalar avoids multi-character
        # event truncation in Cocoa text views. Keep surrogate pairs intact.
        for char in text:
            self.abort_check()
            self._post_unicode(char)
            if self.type_delay:
                self._sleep(self.type_delay)

    def _type_via_clipboard(self, text: str) -> None:
        from typing_mac import paste_preserving_items

        def paste():
            self.abort_check()
            self._hold_and_press(["CMD"], "V")
            time.sleep(0.1 + min(0.4, len(text) / 400))

        paste_preserving_items(text, paste)

    def _hold_and_press(self, mods: Sequence[str], key: str) -> None:
        flags = _flags_for(mods)
        code = KEYCODES[_norm_key(key)]
        self._post_key(code, True, flags)
        try:
            time.sleep(0.02)
        finally:
            self._post_key(code, False, flags)

    def wait(self, seconds: float) -> None:
        self._sleep(float(seconds))
