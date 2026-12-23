"""Screen label model and exact-label matching (ported from OpenSkydive).

Coordinates are in display points with a top-left origin, matching the local
cursor backend. Label IDs are scene-local and never carried across frames.
"""

from __future__ import annotations

from dataclasses import dataclass

from errors import LabelError
from textutil import search_key, spelling

MAX_TARGETS = 300
MAX_LABEL_LENGTH = 180


@dataclass
class Target:
    id: int
    label: str
    x: float
    y: float
    width: float
    height: float

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    def contains(self, point: tuple[float, float], pad: float = 3.0) -> bool:
        px, py = point
        return (
            self.x - pad <= px <= self.x + self.width + pad
            and self.y - pad <= py <= self.y + self.height + pad
        )

    @property
    def bounds_valid(self) -> bool:
        return self.width > 0 and self.height > 0


class Scene:
    """A single observation: display bounds in points plus OCR targets."""

    def __init__(self, targets: list[Target], width: float, height: float) -> None:
        self.targets = list(targets)
        self.width = float(width)
        self.height = float(height)

    def in_bounds(self, point: tuple[float, float]) -> bool:
        x, y = point
        return 0.0 <= x <= self.width and 0.0 <= y <= self.height

    def find(self, name: str) -> Target:
        """Loose label lookup for explicit commands: exact key, then substring."""
        query = search_key(name)
        if not query:
            raise LabelError("Name a visible label.")
        exact = [t for t in self.targets if search_key(t.label) == query]
        candidates = exact or [t for t in self.targets if query in search_key(t.label)]
        if not candidates:
            raise LabelError(f"I couldn't see “{name}”. Try its exact label, or scroll it into view.")
        if len(candidates) > 1:
            raise LabelError(
                f"I found {len(candidates)} matches for “{name}”. Use a longer label or a location."
            )
        return candidates[0]


_DESCRIPTORS = {"button", "field", "tab", "link", "checkbox", "menu"}


def variants(name: str, literal: bool) -> set[str]:
    """Literal wording plus common spoken UI descriptions (e.g. “Star button”)."""
    value = spelling(name)
    names: set[str] = {value}
    if literal:
        return names
    if value and value[-1] in ".?!":
        value = value[:-1]
        names.add(value)
    bare = value[4:] if value.startswith("the ") else value
    if bare in _DESCRIPTORS:
        return names
    names.add(bare)
    parts = value.split(" ")
    last = parts[-1] if parts else ""
    if last in _DESCRIPTORS:
        for candidate in (value, bare):
            if len(candidate) > len(last):
                names.add(candidate[: -(len(last) + 1)])
    return names


def match(name: str, scene: Scene, literal: bool = True) -> Target | None:
    """Resolve a unique exact label, or None when nothing matches.

    Raises LabelError when competing labels exist or the match is incomplete.
    """
    if len(scene.targets) >= MAX_TARGETS:
        return None  # OCR hit the label limit; do not trust shortcut matching.
    names = variants(name, literal)
    keys = {search_key(n) for n in names} - {""}
    matches = [t for t in scene.targets if search_key(t.label) in keys]
    if not matches:
        return None
    if len(matches) != 1 or spelling(matches[0].label) not in names:
        raise LabelError(f"The label “{name}” is ambiguous. Specify a location or quote its exact text.")
    target = matches[0]
    if (
        len(target.label) >= MAX_LABEL_LENGTH
        or target.id <= 0
        or sum(1 for t in scene.targets if t.id == target.id) != 1
        or not target.bounds_valid
        or not scene.in_bounds(target.center)
    ):
        raise LabelError("That screen label is incomplete. Check the screen and try again.")
    return target
