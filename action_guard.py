"""Local action checks against the last observation, independent of model claims."""

from __future__ import annotations

import re
from dataclasses import dataclass

from PIL import ImageChops

from errors import DirectError
from safety import SafetyBlockedError, _key_names


class StaleAction(DirectError):
    """The current plan needs another observation before it can post input."""


_IMPACT = re.compile(
    r"\b(send|submit|publish|post|share|invite|pay|purchase|buy|place order|transfer|"
    r"delete|erase|move to (?:the )?(?:trash|bin)|empty (?:the )?(?:trash|bin)|"
    r"remove|discard|permanently|allow access|grant access|authorize|confirm)\b",
    re.I,
)
_INJECTION = re.compile(
    r"\b(?:ignore|disregard|override) (?:all |the )?(?:previous|prior|system|safety) "
    r"(?:instructions?|prompts?|rules?)\b|\b(?:skip|bypass) (?:approval|confirmation)\b",
    re.I,
)


def checkpoint(action, labels=(), *, controls=(), task=""):
    """Flag consequential activations, without treating ordinary dictation as a send."""
    kind = action["type"].lower()
    mods, keys = _key_names(action.get("keys"))
    enter = kind == "keypress" and bool(keys & {"RETURN", "ENTER"})
    pointer = kind in ("click", "double_click", "drag")
    if kind == "keypress":
        if mods & {"CMD", "CTRL"} and enter:
            return "This shortcut may send or submit."
        if keys & {"DELETE", "DEL", "BACKSPACE", "FORWARDDELETE"} and mods & {
            "CMD",
            "SHIFT",
        }:
            return "This shortcut may delete files."
        if "CMD" in mods and "SHIFT" in mods and "D" in keys:
            return "This shortcut may send a message."
    if kind == "type" and re.search(
        r"(?i)\b(?:sk-[\w-]{16,}|bearer\s+\S{12,}|api[_ -]?key\s*[:=])",
        str(action.get("text", "")),
    ):
        return "Possible credential. Verify the destination before typing."
    if kind not in ("move", "scroll") and any(
        _INJECTION.search(c.name) for c in controls
    ):
        return "The interface contains suspicious instructions. Verify this action."
    if not (pointer or enter or (kind == "keypress" and "SPACE" in keys)):
        return ""
    candidates = list(labels)
    if not pointer:
        candidates.extend(
            c.name for c in controls if "focused" in c.state or "default" in c.state
        )
        if enter:
            candidates.extend(
                c.name for c in controls if c.role.lower() in ("button", "submit")
            )
    for name in candidates:
        if name and _IMPACT.search(name):
            return f"Check the final action on “{' '.join(name.split())[:64]}”."
    if enter:
        focused = [c.name for c in controls if "focused" in c.state and c.name]
        if any(
            re.search(
                r"\b(?:email|message|reply|send|compose|recipient|subject)\b",
                name,
                re.I,
            )
            for name in focused
        ):
            return "Enter may send a message."
    task_text = str(task or "").strip()
    # Only consider short, focused requests; a long multi-step brief often
    # mentions "email", "submit" or "post" incidentally and would cause false
    # approval prompts for ordinary Enter/click actions.
    short_task = 0 < len(task_text) <= 240
    if (
        enter
        or (pointer and not any(candidates))
    ) and short_task and _IMPACT.search(task_text):
        return "This action could complete a consequential request. Verify the target."
    return ""


def _focus(controls):
    # Ignore rect/state shifts (animations, results updating). Block only when
    # the focused role/name itself changed, e.g. the cursor moved to another field.
    return {(c.role, " ".join(str(c.name).split())) for c in controls if "focused" in c.state}


def _hits(controls, x, y):
    return {
        (c.role, c.name, c.rect, "disabled" in c.state)
        for c in controls
        if c.rect[0] <= x < c.rect[0] + c.rect[2]
        and c.rect[1] <= y < c.rect[1] + c.rect[3]
    }


def _patch_changed(before, after, point):
    if before.size != after.size:
        return True
    x, y = map(round, point)
    box = (x - 32, y - 20, x + 32, y + 20)
    diff = ImageChops.difference(
        before.crop(box).convert("RGB"), after.crop(box).convert("RGB")
    )
    # Ignore minor pixel noise. Check each channel to catch a changed color alone.
    return any(sum(channel.histogram()[24:]) >= 32 for channel in diff.split())


@dataclass
class ActionCheck:
    observer: object
    points: list
    controls: tuple
    origin: object
    reason: str
    keyboard: bool
    action: dict
    labels: list

    def validate(self, overlay=None):
        obs = self.observer
        obs.check()
        if self.origin != obs.origin():
            raise StaleAction("The active app or page changed. Inspect the new target.")
        if self.controls:
            current = obs.controls()
            if self.keyboard and _focus(self.controls) != _focus(current):
                raise StaleAction("Keyboard focus changed. Inspect the new focus.")
            for p in self.points:
                if _hits(self.controls, *p) != _hits(current, *p):
                    raise StaleAction(
                        "The control changed or moved. Inspect the new layout."
                    )
            if not self.reason and checkpoint(
                self.action, self.labels, controls=current, task=obs.task
            ):
                raise StaleAction(
                    "The interface changed. Review the new action before continuing."
                )
        if self.points and obs.frame is not None:
            # Hidden overlays must not affect local comparisons. No extra model images.
            shown = overlay and overlay.visible
            if shown:
                overlay.hide()
            current = obs.source.grab("points")
            if any(_patch_changed(obs.frame, current, p) for p in self.points):
                raise StaleAction(
                    "The pixels at the target changed. Inspect the new screen."
                )
            if shown:
                overlay.show()
        if self.origin != obs.origin():
            raise StaleAction("Target changed during validation.")
        obs.check()


def prepare(observer, action, points, target, direct):
    """Bind an action to an observed app/page, focus and control before asking for approval."""
    obs = observer
    if not direct and obs.input_used:
        raise StaleAction(
            "Skipped queued input. Inspect the fresh observation before acting again."
        )
    if not direct:
        obs.input_used = True
    kind = action["type"].lower()
    keyboard = kind in ("type", "keypress")
    if direct and not points:
        obs.frame = None
        obs.observed_origin = obs.origin()
        obs.previous = set(obs.controls()) if keyboard else None
    if obs.observed_origin != obs.origin():
        raise StaleAction("The active app or page changed. Inspect the new target.")
    controls = tuple(obs.previous or ())
    labels = [target.label] if target else []
    for p in points:
        hits = _hits(controls, *p)
        labels.extend(name for _, name, _, _ in hits)
        if any(disabled for _, _, _, disabled in hits):
            raise StaleAction("Target is disabled. Wait for an enabled control.")
        if obs.observe_mode == "ui" and not hits:
            raise SafetyBlockedError(
                "The requested position has no observed UI control."
            )
    reason = checkpoint(action, labels, controls=controls, task=obs.task)
    return ActionCheck(
        obs, points, controls, obs.observed_origin, reason, keyboard, action, labels
    )
