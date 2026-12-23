"""Translate computer-use actions into macOS mouse/keyboard input."""

from __future__ import annotations

import threading
from typing import Any

from action_guard import StaleAction, checkpoint, prepare
from errors import DirectError
from safety import AbortedError, DeclinedError, SafetyBlockedError, SafetyGate

# One physical mouse/keyboard: every GUI input action is serialized behind this.
GUI_LOCK = threading.RLock()

MARKER_ACTIONS = {"point", "circle", "box", "arrow", "note", "clear"}
INTERNAL_ACTIONS = {"write_note", "read_notes", "remember"}
INPUT_ACTIONS = {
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
_ASSIST_NAV = {"LEFT", "RIGHT", "UP", "DOWN", "TAB", "PAGEUP", "PAGEDOWN"}


def _get(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def action_to_dict(action: Any) -> dict:
    """Normalize an API action object (pydantic model or dict) into a dict."""
    if isinstance(action, dict):
        return dict(action)
    if hasattr(action, "model_dump"):
        return action.model_dump(exclude_none=True)
    data: dict[str, Any] = {}
    for key in ("type", "x", "y", "button", "keys", "text", "path", "scroll_x", "scroll_y", "key", "value", "seconds", "app"):
        value = getattr(action, key, None)
        if value is not None:
            data[key] = value
    return data


def _short(text: str, limit: int = 90) -> str:
    text = text.replace("\n", "\\n").replace("\r", "\\r")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _cue_label(act, target=None) -> str:
    """Describe an action without repeating typed contents or URLs on screen."""
    kind = act["type"].lower()
    keys = "+".join(map(str, act.get("keys") or []))
    if kind == "type":
        return "Type the requested text"
    if kind == "open_url":
        return "Open the requested link"
    if kind == "open":
        return "Open " + _short(str(act.get("text", "")))
    if kind == "keypress":
        return "Press " + keys
    if kind == "scroll":
        dx, dy = act.get("scroll_x", 0), act.get("scroll_y", 0)
        if not (dx or dy):
            return "Scroll"
        if abs(dy) >= abs(dx):
            return "Scroll down" if dy > 0 else "Scroll up"
        return "Scroll right" if dx > 0 else "Scroll left"
    name = _short(target.label, 52) if target and target.label else ""
    label = {"move": "Move to", "double_click": "Double-click", "drag": "Drag"}.get(kind, "Click")
    if kind == "click":
        button = str(act.get("button", "left"))
        if not name:
            label = f"click {button}"
        elif button != "left":
            label = f"{button.capitalize()}-click"
    if name:
        label += f" “{name}”"
    if keys:
        label = f"Hold {keys} and {label[0].lower()}{label[1:]}"
    return label


class Executor:
    """Executes normalized computer actions on the selected input backend."""

    def __init__(
        self,
        inp,
        safety: SafetyGate,
        *,
        overlay=None,
        point_width: int = 0,
        point_height: int = 0,
        coord_scale: tuple[float, float] = (1.0, 1.0),
        wait_seconds: float = 1.0,
        layout=None,
        abort_check=None,
        yield_to_user=None,
        request_image=None,
        control_at=None,
        observer=None,
        guide_step=None,
    ) -> None:
        self.inp = inp
        self.layout = layout
        self.abort_check = abort_check
        self.yield_to_user = yield_to_user
        self.request_image = request_image
        self.safety = safety
        self.overlay = overlay
        self.control_at = control_at
        self.observer = observer
        self.guide_step = guide_step
        self.begin_task()
        self.point_width = point_width
        self.point_height = point_height
        self.scale_x, self.scale_y = coord_scale
        self.wait_seconds = wait_seconds

    def set_coord_scale(self, scale_x: float, scale_y: float) -> None:
        self.scale_x, self.scale_y = float(scale_x), float(scale_y)

    def _pt(
        self,
        x: float,
        y: float,
        scale: tuple[float, float] | None = None,
    ) -> tuple[float, float]:
        sx, sy = scale if scale is not None else (self.scale_x, self.scale_y)
        px = float(x) / sx
        py = float(y) / sy
        if self.point_width:
            px = min(max(px, 0.0), self.point_width - 1.0)
        if self.point_height:
            py = min(max(py, 0.0), self.point_height - 1.0)
        return self.layout.global_point(px, py) if self.layout else (px, py)

    def begin_task(self):
        self.step = 0
        self.anchor = None

    def _note_position(self):
        if self.anchor is not None:
            return self.anchor
        from input_mac import current_position

        x, y = current_position()
        if self.layout and not any(d.contains(x, y) for d in self.layout.displays):
            display = self.layout.displays[0]
            return display.x + 32, display.y + 64
        return x, y

    def _ensure_overlay(self):
        if self.overlay is None:
            return None
        if hasattr(self.overlay, "ensure") and self.overlay.ensure() is False:
            raise DirectError("Could not start the desktop overlay.")
        return self.overlay

    # -- non-input markers and guide mode -----------------------------
    def _mark(self, act: dict, scale: tuple[float, float] | None = None) -> str:
        atype = str(act.get("type", "")).lower()
        overlay = self.overlay if atype == "clear" else self._ensure_overlay()
        if atype == "clear":
            self.anchor = None
            if overlay is not None:
                overlay.clear()
            return "clear marks"
        text = str(act.get("text") or "")
        if atype == "note":
            if act.get("x") is not None and act.get("y") is not None:
                px, py = self._pt(act["x"], act["y"], scale)
            else:
                px, py = self._note_position()
            if overlay is not None:
                overlay.note(text or "note", px, py)
            return f'note "{text}"'
        if atype == "point":
            px, py = self._pt(act.get("x", 0), act.get("y", 0), scale)
            self.anchor = px, py
            if overlay is not None:
                overlay.marker("point", x=px, y=py, text=text)
            return f"point at ({px:.0f}, {py:.0f})"
        if atype == "arrow":
            x1, y1 = self._pt(act.get("x", 0), act.get("y", 0), scale)
            x2, y2 = self._pt(act.get("end_x", 0), act.get("end_y", 0), scale)
            self.anchor = x2, y2
            if overlay is not None:
                overlay.marker("arrow", x=x1, y=y1, x2=x2, y2=y2, text=text)
            return f"arrow ({x1:.0f}, {y1:.0f}) -> ({x2:.0f}, {y2:.0f})"
        # circle / box: bounds in screenshot coordinates
        x, y = self._pt(act.get("x", 0), act.get("y", 0), scale)
        sx, sy = scale if scale is not None else (self.scale_x, self.scale_y)
        width = float(act.get("width", 0)) / sx
        height = float(act.get("height", 0)) / sy
        if width <= 0 or height <= 0:
            width, height = 48.0, 32.0
            x, y = x - width / 2.0, y - height / 2.0
        self.anchor = x + width / 2, y + height / 2
        if overlay is not None:
            overlay.marker(atype, x=x, y=y, width=width, height=height, text=text)
        return f"{atype} at ({x:.0f}, {y:.0f}) {width:.0f}x{height:.0f}"

    def _cue(self, act, scale, target, guide):
        """Render the proposed action before approval. All positions here are global points."""
        kind = act["type"].lower()
        overlay = self._ensure_overlay() if guide else self.overlay
        self.step += 1
        if overlay:
            overlay.clear()
        if kind in ("click", "double_click", "move", "scroll", "drag"):
            if kind == "drag":
                path = act.get("path") or []
                if not path:
                    return "empty drag"
                x, y = self._pt(_get(path[0], "x"), _get(path[0], "y"), scale)
                ex, ey = self._pt(_get(path[-1], "x"), _get(path[-1], "y"), scale)
            else:
                x, y = self._pt(act.get("x", 0), act.get("y", 0), scale)
            self.anchor = x, y
            ox, oy = (self.layout.x, self.layout.y) if self.layout else (0, 0)
            if target is None and self.control_at:
                target = self.control_at(x - ox, y - oy)
            if overlay:
                if kind == "drag" and hasattr(overlay, "marker"):
                    overlay.marker("arrow", x=x, y=y, x2=ex, y2=ey)
                elif guide:
                    overlay.marker("circle", x=x - 16, y=y - 16, width=32, height=32)
                else:
                    overlay.cursor(x, y)
                if target and hasattr(overlay, "highlight"):
                    overlay.highlight(ox + target.x - 4, oy + target.y - 4,
                                      target.width + 8, target.height + 8)
        else:
            x, y = self._note_position()
        text = f"Step {self.step}  ·  {_cue_label(act, target)}"
        if overlay:
            overlay.note(text, x, y)
        if guide and self.guide_step:
            self.guide_step(text)
            if overlay:
                overlay.hide()
        return text

    def perform(
        self,
        action: Any,
        coord_scale: tuple[float, float] | None = None,
        direct: bool = False,
    ) -> str:
        # All GUI input is single-threaded behind one OS-wide mutex.
        act_dict = action_to_dict(action)
        atype = str(act_dict.get("type", "")).lower()
        with GUI_LOCK:
            runtime = None
            track = False
            try:
                from runtime import current_runtime

                runtime = current_runtime()
                track = (
                    runtime is not None
                    and atype in INPUT_ACTIONS
                    and self.safety.mode != "guide"
                )
                if track:
                    runtime.begin_action(act_dict, self.observer)
                result = self._perform(act_dict, coord_scale, direct)
                if track:
                    runtime.set_action_result(result)
                return result
            except (AbortedError, DeclinedError, StaleAction):
                if track and runtime is not None:
                    runtime.cancel_action()
                raise
            except Exception as exc:
                if track and runtime is not None:
                    runtime.cancel_action()
                    runtime.record_action_error(act_dict, str(exc))
                if not direct and getattr(self.inp, "background", False):
                    raise SafetyBlockedError(f"Background action stopped: {exc}") from exc
                raise

    def _internal(self, act: dict) -> str:
        from runtime import current_runtime

        runtime = current_runtime()
        if runtime is None:
            raise DirectError("Task scratchpad is unavailable for this action.")
        atype = str(act.get("type", "")).lower()
        if atype == "write_note":
            key = str(act.get("key") or "note")
            value = str(act.get("value") or act.get("text") or "")
            saved = runtime.scratchpad.write(key, value)
            return f"note saved: {saved}"
        if atype == "read_notes":
            return "notes: " + runtime.scratchpad.render(max_chars=1200)
        if atype == "remember":
            key = str(act.get("key") or "preference").strip()
            value = str(act.get("value") or act.get("text") or "").strip()
            if key.lower().startswith("app:"):
                app = key.split(":", 1)[1].strip()
                runtime.longterm.add_app_rule(app, value)
                return f"remembered app rule for future tasks: {app}"
            runtime.longterm.remember(key, value)
            return f"remembered for future tasks: {key}"
        raise DirectError(f"Unsupported internal action {atype!r}.")

    def _perform(self, act: dict, scale: tuple[float, float] | None, direct: bool) -> str:
        atype = str(act.get("type", "")).lower()
        if atype in INTERNAL_ACTIONS:
            return self._internal(act)

        self.safety.check_app()
        target = act.pop("_target", None) if direct else None

        # Markers are annotations, never desktop input and never need approval.
        if atype in MARKER_ACTIONS:
            if getattr(self.inp, "background", False):
                raise DirectError("Desktop annotations are unavailable in background mode.")
            return self._mark(act, scale)

        if atype in INPUT_ACTIONS:
            if self.abort_check:
                self.abort_check()
            if self.safety.mode == "guide":
                return "guide: " + self._cue(act, scale, target, True)
            if self.yield_to_user:
                # Hardware input always wins: wait for the user to go idle before
                # inspecting safety and posting synthetic OS input.
                self.yield_to_user()
            points = []
            if atype in ("click", "double_click"):
                points.append(self._pt(act["x"], act["y"], scale))
            elif atype == "drag" and act.get("path"):
                for p in (act["path"][0], act["path"][-1]):
                    points.append(self._pt(_get(p, "x"), _get(p, "y"), scale))
            if self.layout:
                points = [(x-self.layout.x, y-self.layout.y) for x, y in points]
            if target is None and points and self.control_at:
                target = self.control_at(*points[0])
            check = prepare(self.observer, act, points, target, direct) if self.observer else None
            reason = check.reason if check else checkpoint(act, [target.label] if target else [])
            if self.overlay and getattr(self.overlay, "automatic", True):
                self._cue(act, scale, target, False)
            self.safety.review(act, direct=direct, checkpoint=reason)
            if check:
                if points and getattr(self.inp, "approach_before_validation", False) is True:
                    if self.abort_check:
                        self.abort_check()
                    self.safety.check_app()
                    if check.origin != self.observer.origin():
                        raise StaleAction("Active target changed during review.")
                    self.inp.move(*self.observer.layout.global_point(*points[0]))
                check.validate(self.overlay)
            if self.abort_check:
                self.abort_check()
            self.safety.check_app()
            if self.layout:
                self.layout.check()

        if atype == "move":
            px, py = self._pt(act["x"], act["y"], scale)
            self.inp.move(px, py)
            return f"move pointer to ({px:.0f}, {py:.0f})"

        if atype in ("click", "double_click"):
            button = str(act.get("button", "left")).lower() if atype == "click" else "left"
            count = 2 if atype == "double_click" else 1
            keys = act.get("keys") or []
            px, py = self._pt(act["x"], act["y"], scale)
            label = "double-click" if count == 2 else f"click {button}"
            if keys:
                label += " +" + "+".join(str(k) for k in keys)
            self.inp.click(px, py, button=button, count=count, keys=keys)
            return f"{label} at ({px:.0f}, {py:.0f})"

        if atype == "drag":
            raw_path = act.get("path") or []
            points = [self._pt(_get(p, "x"), _get(p, "y"), scale) for p in raw_path]
            if not points:
                return "drag with empty path skipped"
            keys = act.get("keys") or []
            self.inp.drag(points, keys=keys)
            return (
                f"drag ({points[0][0]:.0f}, {points[0][1]:.0f}) -> "
                f"({points[-1][0]:.0f}, {points[-1][1]:.0f}) [{len(points)} pts]"
            )

        if atype == "scroll":
            px, py = self._pt(act.get("x", 0), act.get("y", 0), scale)
            sx = int(act.get("scroll_x", 0))
            sy = int(act.get("scroll_y", 0))
            keys = act.get("keys") or []
            self.inp.scroll(px, py, sx, sy, keys=keys)
            return f"scroll at ({px:.0f}, {py:.0f}) dx={sx} dy={sy}"

        if atype == "type":
            text = str(act.get("text", ""))
            shown = "[content hidden]" if reason else _short(text)
            self.inp.type_text(text)
            return f'type "{shown}"'

        if atype == "keypress":
            keys = [str(k) for k in (act.get("keys") or [])]
            self.inp.keypress(keys)
            return "keypress " + "+".join(keys)

        if atype == "open":
            name = str(act.get("text", ""))
            path = str(act.get("path") or "").strip()
            if path:
                launched = self.inp.open_app(name, path)
                return f"open {launched} path {path}"
            launched = self.inp.open_app(name)
            return f"open {launched}"

        if atype == "open_url":
            opened = self.inp.open_url(str(act.get("text", "")))
            return f"open url {opened}"

        if atype == "wait":
            seconds = act.get("seconds")
            seconds = self.wait_seconds if seconds is None else float(seconds)
            self.inp.wait(seconds)
            return f"wait {seconds:g}s"

        if atype == "screenshot":
            if self.request_image:
                self.request_image()
            return "screenshot"

        if getattr(self.inp, "background", False):
            raise DirectError(f"Unsupported background action {atype!r}.")
        return f"skip unsupported action {atype!r}"
