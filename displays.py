"""A point-space canvas for any arrangement of macOS displays."""

from dataclasses import dataclass

import Quartz

from errors import DirectError
from safety import SafetyBlockedError


@dataclass(frozen=True)
class Display:
    id: int
    x: int
    y: int
    width: int
    height: int

    def contains(self, x, y):
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height


def connected():
    error, ids, count = Quartz.CGGetActiveDisplayList(64, None, None)
    if error or not count:
        raise DirectError("Could not enumerate the connected displays.")
    main = Quartz.CGMainDisplayID()
    result = []
    for number in sorted(ids[:count], key=lambda n: n != main):
        bounds = Quartz.CGDisplayBounds(number)
        result.append(Display(number, *map(round, (*bounds.origin, *bounds.size))))
    return result


class Layout:
    def __init__(self, selection="primary"):
        self.available = connected()
        if selection == "all":
            self.displays = self.available
        else:
            index = 1 if selection == "primary" else int(selection) if selection.isdigit() else 0
            if not 1 <= index <= len(self.available):
                raise DirectError("Invalid --display. Use --list-displays to see available numbers.")
            self.displays = [self.available[index - 1]]
        self.x = min(d.x for d in self.displays)
        self.y = min(d.y for d in self.displays)
        self.width = max(d.x + d.width for d in self.displays) - self.x
        self.height = max(d.y + d.height for d in self.displays) - self.y
        self.bounds = (self.x, self.y, self.width, self.height)

    def check(self):
        if connected() != self.available:
            raise SafetyBlockedError(
                "Display layout changed. Restart Skydive to refresh the coordinates."
            )

    def global_point(self, x, y):
        gx, gy = x + self.x, y + self.y
        if not any(d.contains(gx, gy) for d in self.displays):
            raise SafetyBlockedError("That point is in a gap between displays.")
        return gx, gy

    def describe(self):
        return " ".join(
            f"Display {self.available.index(d)+1} starts at ({d.x-self.x},{d.y-self.y}), "
            f"size {d.width}x{d.height}."
            for d in self.displays
        )
