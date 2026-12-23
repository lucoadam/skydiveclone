"""Local parser for explicit English desktop commands (ported from OpenSkydive).

Either the entire sequence parses or none of it executes. Quoted dictation can
contain the word “then”.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import input_mac
from mac_apps import validate_app_name

MAX_COMMANDS = 16

_MARKER_ACTIONS = {"point", "circle", "box", "arrow", "note", "clear"}
_POLITE_ACTIONS = {"click", "double_click", "right_click", "point", "circle", "box"}
_POLITE_PREFIX = re.compile(r"^(?:can|could|would|will)\s+you\s+", re.IGNORECASE)
_POLITE_NAME = re.compile(r"^[^\W_]+(?:[ -][^\W_]+){0,7}$", re.UNICODE)
_POLITE_FORBIDDEN = re.compile(
    r"\b(?:and|or|then|not|never|unless|if|except|instead|but|without|before|after|when|while)\b",
    re.IGNORECASE,
)
_SPLIT = re.compile(r"(?i),?\s+(?:and\s+)?then\s+|;\s+")
_NON_QUOTED_COMPOUND = re.compile(r"(?i)\s+(?:and|in|with|for|from|on|into|using)\s+")


@dataclass
class Command:
    action: str
    text: str = ""
    name: str | None = None
    destination: str | None = None
    literal: bool = False
    direction: str = ""
    keys: list[str] = field(default_factory=list)

    @property
    def needs_labels(self) -> bool:
        return self.name is not None or self.destination is not None

    @property
    def is_marker(self) -> bool:
        return self.action in _MARKER_ACTIONS


_KEY_ALIASES = {
    "return": "RETURN",
    "enter": "RETURN",
    "tab": "TAB",
    "space": "SPACE",
    "delete": "BACKSPACE",
    "backspace": "BACKSPACE",
    "esc": "ESC",
    "escape": "ESC",
    "home": "HOME",
    "pageup": "PAGEUP",
    "end": "END",
    "pagedown": "PAGEDOWN",
    "left": "LEFT",
    "right": "RIGHT",
    "down": "DOWN",
    "up": "UP",
}

_MODIFIER_ALIASES = {
    "cmd": "CMD",
    "command": "CMD",
    "⌘": "CMD",
    "ctrl": "CTRL",
    "control": "CTRL",
    "⌃": "CTRL",
    "option": "ALT",
    "alt": "ALT",
    "⌥": "ALT",
    "shift": "SHIFT",
    "⇧": "SHIFT",
}


def parse_chord(raw: str) -> list[str]:
    """Parse “command+f”, “cmd+shift+t” or “enter” into local key names."""
    value = str(raw).strip().lower().replace("plus", "+")
    parts = [p for p in re.split(r"[+\s]+", value) if p]
    if not parts:
        raise ValueError("Unsupported shortcut.")
    key = parts[-1]
    mods: list[str] = []
    for part in parts[:-1]:
        canonical = _MODIFIER_ALIASES.get(part)
        if canonical is None:
            raise ValueError(f"Unknown modifier “{part}”.")
        if canonical not in mods:
            mods.append(canonical)
    canonical_key = _KEY_ALIASES.get(key)
    if canonical_key is None:
        if len(key) == 1:
            canonical_key = key.upper() if key.isalpha() else key
        else:
            canonical_key = key.replace("_", "").replace("-", "").upper()
    if canonical_key not in input_mac.KEYCODES:
        raise ValueError("Unsupported shortcut. Try “press command+f”.")
    return mods + [canonical_key]


def parse(raw: str, *, allow_urls: bool = False) -> list[Command] | None:
    """Parse a full direct-command sequence; None if any segment is unsupported."""
    value = str(raw).strip().replace("“", '"').replace("”", '"')
    if not value:
        return None
    segments = _split(value)
    if len(segments) > MAX_COMMANDS:
        return None
    commands: list[Command] = []
    for segment in segments:
        command = _one(segment, allow_urls)
        if command is None:
            return None
        commands.append(command)
    return commands


def _split(value: str) -> list[str]:
    segments: list[str] = []
    start = 0
    for match in _SPLIT.finditer(value):
        prefix = value[start:match.start()]
        if prefix.count('"') % 2 == 0:
            segments.append(prefix)
            start = match.end()
    segments.append(value[start:])
    return segments


def _one(source: str, allow_urls: bool) -> Command | None:
    raw = str(source).strip()
    if raw.lower().startswith("please "):
        raw = raw[7:]
    lower = raw.lower()
    if lower in ("clear", "clear marks", "clear annotations", "clear drawings"):
        return Command(action="clear")
    if lower == "wait":
        return Command(action="wait")
    if lower in ("scroll down", "scroll up", "scroll left", "scroll right"):
        return Command(action="scroll", direction=lower.split(" ", 1)[1])
    phrases = (
        ("type ", "type"),
        ("press ", "keypress"),
        ("note ", "note"),
        ("show a note ", "note"),
        ("open ", "open"),
        ("launch ", "open"),
        ("double click ", "double_click"),
        ("double-click ", "double_click"),
        ("right click ", "right_click"),
        ("right-click ", "right_click"),
        ("click on ", "click"),
        ("click ", "click"),
        ("circle ", "circle"),
        ("draw a circle around ", "circle"),
        ("point to ", "point"),
        ("highlight ", "box"),
        ("outline ", "box"),
        ("move to ", "move"),
        ("draw an arrow from ", "arrow"),
        ("drag ", "drag"),
    )
    for prefix, action in phrases:
        if not lower.startswith(prefix):
            continue
        tail = raw[len(prefix):].strip()
        quoted = len(tail) >= 2 and tail.startswith('"') and tail.endswith('"')
        if quoted:
            tail = tail[1:-1]
        if not tail:
            return None
        if (
            not quoted
            and action not in ("type", "note")
            and _NON_QUOTED_COMPOUND.search(tail) is not None
        ):
            return None
        if action in ("type", "note"):
            return Command(action=action, text=tail)
        if action == "open":
            if allow_urls and tail.lower().startswith(("https://", "http://")) and not re.search(r"\s", tail):
                return Command(action="open_url", text=tail)
            if not validate_app_name(tail):
                return None
            return Command(action="open", text=tail, literal=quoted)
        if action == "keypress":
            try:
                keys = parse_chord(tail)
            except ValueError:
                return None
            return Command(action="keypress", text=tail, keys=keys)
        if action in ("drag", "arrow"):
            match = re.search(r" to ", tail, re.IGNORECASE)
            if match is None:
                return None
            start = tail[:match.start()].strip()
            end = tail[match.end():].strip()
            if not start or not end:
                return None
            return Command(action=action, name=start, destination=end)
        return Command(action=action, name=tail, literal=quoted)
    return None


def parse_polite(goal: str) -> Command | None:
    """Parse a short, single, polite English request for exact-label matching."""
    text = str(goal).strip()
    if not text or len(text) > 160 or "\n" in text or "\r" in text:
        return None
    match = _POLITE_PREFIX.match(text)
    if match is None:
        return None
    text = text[match.end():]
    if text and text[-1] in ".?!":
        text = text[:-1]
    commands = parse(text)
    if not commands or len(commands) != 1:
        return None
    command = commands[0]
    if command.action not in _POLITE_ACTIONS or not command.name or command.destination is not None:
        return None
    if not _POLITE_NAME.match(command.name) or _POLITE_FORBIDDEN.search(command.name):
        return None
    return command
