"""Local fast path for explicit commands and unique exact labels.

Ported from OpenSkydive's Command + ExactLabel shortcut: a fully parsed direct
command runs without a model call; a single polite click-like request can
resolve a unique Apple Vision OCR label. Everything is still checked by the
active safety mode before input is posted.
"""

from __future__ import annotations

from dataclasses import dataclass

import commands as command_parser
from errors import DirectError, LabelError
from labels import Scene, Target, match as match_exact
from vision_ocr import OCRUnavailable, recognize as recognize_vision


@dataclass
class DirectOutcome:
    text: str
    has_markers: bool = False
    memory_summary: str = ""
    reference_label: str | None = None


def _memory_summary(sequence):
    parts = []
    for cmd in sequence:
        if cmd.action in ("type", "open_url", "note"):
            parts.append(cmd.action + " [content omitted]")
        elif cmd.name:
            parts.append(cmd.action + " " + cmd.name + (" to " + cmd.destination if cmd.destination else ""))
        else:
            parts.append((cmd.action + " " + (cmd.direction or cmd.text)).strip())
    return " then ".join(parts)


def _build_action(
    cmd: command_parser.Command,
    start: Target | None,
    end: Target | None,
    width: float,
    height: float,
) -> dict:
    action = cmd.action
    if action == "type":
        return {"type": "type", "text": cmd.text}
    if action == "keypress":
        return {"type": "keypress", "keys": list(cmd.keys)}
    if action in ("open", "open_url"):
        return {"type": action, "text": cmd.text}
    if action == "clear":
        return {"type": "clear"}
    if action == "wait":
        return {"type": "wait"}
    if action == "note":
        return {"type": "note", "text": cmd.text}
    if action == "scroll":
        # API convention: positive scroll_y scrolls down, positive x right.
        sx = sy = 0
        if cmd.direction == "down":
            sy = 420
        elif cmd.direction == "up":
            sy = -420
        elif cmd.direction == "right":
            sx = 420
        elif cmd.direction == "left":
            sx = -420
        return {"type": "scroll", "x": width / 2.0, "y": height / 2.0, "scroll_x": sx, "scroll_y": sy}
    if start is None:
        raise LabelError("Name a visible label.")
    cx, cy = start.center
    if action == "click":
        return {"type": "click", "x": cx, "y": cy, "button": "left"}
    if action == "double_click":
        return {"type": "double_click", "x": cx, "y": cy}
    if action == "right_click":
        return {"type": "click", "x": cx, "y": cy, "button": "right"}
    if action == "move":
        return {"type": "move", "x": cx, "y": cy}
    if action == "point":
        return {"type": "point", "x": cx, "y": cy}
    if action == "circle":
        return {"type": "circle", "x": start.x, "y": start.y, "width": start.width, "height": start.height}
    if action == "box":
        return {"type": "box", "x": start.x, "y": start.y, "width": start.width, "height": start.height}
    if action in ("arrow", "drag"):
        if end is None:
            raise LabelError("Name a visible destination label.")
        ex, ey = end.center
        if action == "arrow":
            return {"type": "arrow", "x": cx, "y": cy, "end_x": ex, "end_y": ey}
        return {"type": "drag", "path": [{"x": cx, "y": cy}, {"x": ex, "y": ey}]}
    raise DirectError(f"Unsupported direct action {action!r}.")


def try_direct(
    task: str,
    *,
    capture,
    executor,
    overlay=None,
    abort=None,
    prefer_exact_labels: bool = True,
    has_instructions: bool = False,
    label_reader=None,
    on_step=None,
    bar_session=False,
    previous_label=None,
    has_context=False,
) -> DirectOutcome | None:
    """Run a parsed direct/polite-exact request locally.

    Returns None when the request should go to the model planner. Raises
    DirectError when a parsed command matched but could not be safely resolved.
    Labels are observed fresh before each label-dependent step, as upstream does.
    """
    explicit = command_parser.parse(task, allow_urls=getattr(capture, "background", False))
    polite = None
    exact_mode = False
    if explicit is None and prefer_exact_labels and not has_instructions:
        polite = command_parser.parse_polite(task)
    if explicit is not None:
        sequence = explicit
    elif polite is not None:
        sequence = [polite]
        exact_mode = True
    else:
        return None

    # Resolve simple references using a fresh exact match, never old coordinates.
    reference = False
    if bar_session:
        references = {"it", "that", "this", "that one", "the same one"}
        for cmd in sequence:
            if cmd.literal:
                continue
            name = cmd.name or (cmd.text if cmd.action == "open" else "")
            if name.casefold().rstrip(".?!") in references:
                if not has_context:
                    raise LabelError("Name the target or quote its exact label. No recent context is available.")
                if not previous_label or not cmd.name or cmd.destination or len(sequence) != 1:
                    return None
                cmd.name, cmd.literal = previous_label, True
                reference = exact_mode = True

    safety = getattr(executor, "safety", None)
    if safety is not None:
        safety.check_app()

    width = float(getattr(capture, "point_width", 0) or 0)
    height = float(getattr(capture, "point_height", 0) or 0)

    def observe(cmd) -> Scene:
        nonlocal width, height
        if overlay is not None:
            # Never OCR our own annotations or HUD.
            try:
                overlay.hide()
            except Exception:
                pass
        if label_reader is None and hasattr(capture, "targets"):
            semantic = Scene(capture.targets(), width, height)
            names = [name for name in (cmd.name, cmd.destination) if name]
            if getattr(capture, "observe_mode", "") == "ui" or all(
                match_exact(name, semantic, literal=cmd.literal) is not None for name in names
            ):
                return semantic
        try:
            image = capture.grab("points")
        except Exception as exc:
            raise DirectError(f"Could not capture the screen: {exc}") from exc
        if not width or not height:
            width, height = float(image.size[0]), float(image.size[1])
        if label_reader is None:
            try:
                targets = recognize_vision(image, width, height)
            except OCRUnavailable as exc:
                raise DirectError(str(exc)) from exc
        else:
            targets = list(label_reader(image, width, height))
        return Scene(targets, width, height)

    descriptions: list[str] = []
    has_marks = False
    guide_mode = getattr(safety, "mode", "") == "guide"
    for cmd in sequence:
        if abort is not None:
            abort.check()
        scene: Scene | None = None
        start: Target | None = None
        end: Target | None = None
        if cmd.needs_labels:
            scene = observe(cmd)
            if exact_mode:
                start = match_exact(cmd.name or "", scene, literal=cmd.literal)
                if start is None:
                    if reference:
                        raise LabelError("The previous label is no longer visible. Name the current target.")
                    # A polite request that does not uniquely match falls back
                    # to the configured planner, as upstream does.
                    return None
            else:
                start = scene.find(cmd.name) if cmd.name is not None else None
            if cmd.destination is not None:
                end = scene.find(cmd.destination)
        action = _build_action(cmd, start, end, width, height)
        if start is not None:
            action["_target"] = start
        if cmd.action == "scroll" and getattr(capture, "layout", None):
            layout = capture.layout
            display = layout.displays[0]
            action.update(x=display.x-layout.x+display.width/2, y=display.y-layout.y+display.height/2)
        desc = executor.perform(action, coord_scale=(1.0, 1.0), direct=True)
        descriptions.append(desc)
        if on_step is not None:
            try:
                on_step(desc)
            except Exception:
                pass
        action_type = action.get("type")
        if action_type in ("point", "circle", "box", "arrow", "note"):
            has_marks = True
        elif action_type == "clear":
            has_marks = False
        elif guide_mode and action_type in (
            "move",
            "click",
            "double_click",
            "drag",
            "scroll",
            "type",
            "keypress",
            "open",
        ):
            has_marks = True

    if has_marks and overlay is not None and not (guide_mode and executor.guide_step):
        try:
            overlay.show()
        except Exception:
            pass

    if not descriptions:
        return DirectOutcome("Finished")
    last = descriptions[-1]
    if len(descriptions) == 1:
        text = f"Finished · {last}"
    else:
        text = f"Finished {len(descriptions)} steps · {last}"
    label = None
    if start and not end and cmd.name and start.label.casefold() == cmd.name.casefold():
        label = cmd.name
    return DirectOutcome(text, has_markers=has_marks, memory_summary=_memory_summary(sequence),
                         reference_label=label)
