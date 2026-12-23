"""Floating click-through HUD overlay showing the agent pointer and notes.

The main process (``Overlay`` client) talks newline-delimited JSON to a child
process (``python overlay.py --serve``) that owns the transparent AppKit window.
The overlay is hidden before every screenshot so it never appears to the model.
"""

from __future__ import annotations

import base64
import io
import json
import os
import select
import subprocess
import sys
import threading

ACCENT = (1.0, 0.58, 0.16, 1.0)
ACCENT_DIM = (1.0, 0.58, 0.16, 0.12)


def note_origin(x, y, width, height, screen, highlight=None):
    """Place the card below or above its target within the same physical screen."""
    left, top, w, h = screen
    above, below = y - 30, y + 30
    if highlight:
        above = min(above, highlight["y"] - 10)
        below = max(below, highlight["y"] + highlight["height"] + 10)
    bx = max(left + 8, min(left + w - width - 8, x + 22))
    by = below if below + height + 8 <= top + h else above - height
    return bx, max(top + 8, min(top + h - height - 8, by))


def _helper_command(extra: list[str]) -> list[str]:
    """Spawn this helper as a Python script or as a frozen app subcommand."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--skydive-helper", "overlay", *extra]
    return [sys.executable, os.path.abspath(__file__), *extra]


class Overlay:
    """Client that spawns and feeds the HUD subprocess."""

    def __init__(self, enabled: bool = True, bounds=None, displays=()) -> None:
        self.bounds = bounds
        self.displays = displays
        self.automatic = enabled
        self.visible = False
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.enabled = False
        if enabled:
            self.ensure()

    def ensure(self) -> bool:
        """Start the overlay subprocess on demand (e.g. for guide marks)."""
        if self.enabled and self._proc is not None and self._proc.poll() is None:
            return True
        try:
            self._proc = subprocess.Popen(
                _helper_command(["--serve", json.dumps(self.bounds)]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            self.enabled = True
        except Exception as exc:  # pragma: no cover
            print(f"[hud] disabled: {exc}")
            self.enabled = False
        return self.enabled

    def _send(self, payload: dict) -> None:
        if not self.enabled or self._proc is None or self._proc.poll() is not None:
            return
        if self.bounds:
            for key, offset in zip(("x", "y", "x2", "y2"), self.bounds[:2] * 2):
                if key in payload:
                    payload[key] -= offset
        try:
            with self._lock:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
                if payload["type"] != "clear":
                    self.visible = payload["type"] != "hide"
        except Exception:
            self.enabled = False

    def preview(self, image, position) -> None:
        """Show a scaled copy with a private pointer. Never modify the model's frame."""
        from PIL import ImageDraw

        thumb = image.copy()
        thumb.thumbnail((720, 450))
        if position is not None:
            x = position[0] * thumb.width / image.width
            y = position[1] * thumb.height / image.height
            draw = ImageDraw.Draw(thumb)
            for radius, color, thickness in ((16, "#111827", 7), (16, "#ff951e", 4),
                                              (5, "#ff951e", 5)):
                draw.ellipse((x-radius, y-radius, x+radius, y+radius), outline=color, width=thickness)
        buf = io.BytesIO()
        thumb.save(buf, format="JPEG", quality=88)
        self._send({"type": "preview", "data": base64.b64encode(buf.getvalue()).decode("ascii")})

    def cursor(self, x: float, y: float) -> None:
        self._send({"type": "cursor", "x": x, "y": y})

    def note(self, text: str, x: float, y: float) -> None:
        payload = {"type": "note", "x": x, "y": y, "text": text}
        if self.bounds:
            for d in self.displays:
                if d.contains(x, y):
                    payload["screen"] = (d.x-self.bounds[0], d.y-self.bounds[1], d.width, d.height)
                    break
        self._send(payload)

    def highlight(self, x: float, y: float, w: float, h: float, text: str = "") -> None:
        self._send({"type": "highlight", "x": x, "y": y, "width": w, "height": h, "text": text})

    def marker(self, shape: str, **fields) -> None:
        """Draw a persistent annotation: point, circle, box or arrow."""
        self.ensure()
        payload = {"type": "marker", "shape": shape, "text": str(fields.pop("text", ""))}
        payload.update(fields)
        self._send(payload)

    def clear(self) -> None:
        self._send({"type": "clear"})

    def hide(self) -> None:
        if not self.visible or not self.enabled:
            return
        self._send({"type": "hide"})
        # Wait for AppKit to order the window out before a capture, even on cold start.
        proc = self._proc
        if proc and proc.stdout:
            if select.select([proc.stdout], [], [], 2)[0] and proc.stdout.read(1) == "H":
                return
            self.close()

    def show(self) -> None:
        self._send({"type": "show"})

    def close(self) -> None:
        proc, self._proc = self._proc, None
        self.enabled = False
        self.visible = False
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write(json.dumps({"type": "quit"}) + "\n")
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                pass
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stdin:
                proc.stdin.close()


def _serve() -> int:
    import AppKit
    import Foundation

    state: dict = {"pointer": None, "note": None, "highlight": None, "marks": []}
    lock = threading.Lock()

    font_key = getattr(AppKit, "NSFontAttributeName", "NSFont")
    color_key = getattr(AppKit, "NSForegroundColorAttributeName", "NSColor")
    copy_op = getattr(AppKit, "NSCompositingOperationCopy", 1)

    def srgb(r: float, g: float, b: float, a: float = 1.0):
        return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, a)

    class HudView(AppKit.NSView):
        def isOpaque(self):
            return False

        def acceptsFirstMouse_(self, event):
            return False

        def refresh(self):
            self.setNeedsDisplay_(True)

        def doShowRefresh(self):
            win.orderFrontRegardless()
            self.setNeedsDisplay_(True)

        def doHide(self):
            win.orderOut_(None)
            sys.stdout.write("H")
            sys.stdout.flush()

        def doShow(self):
            win.orderFrontRegardless()

        def doQuit(self):
            AppKit.NSApp.terminate_(None)

        def drawRect_(self, rect):
            bounds = self.bounds()
            width = bounds.size.width
            height = bounds.size.height
            with lock:
                pointer = state["pointer"]
                note = state["note"]
                highlight = state["highlight"]
                marks = list(state["marks"])
                preview = state.get("preview")

            # Erase to fully transparent.
            srgb(0, 0, 0, 0).set()
            AppKit.NSRectFillUsingOperation(bounds, copy_op)

            if preview:
                image = AppKit.NSImage.alloc().initWithData_(Foundation.NSData.dataWithBytes_length_(
                    preview, len(preview)))
                if image:
                    size = image.size()
                    scale = min(360 / size.width, 225 / size.height)
                    w, h = size.width * scale, size.height * scale
                    x, y = width - w - 24, 32
                    card = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        Foundation.NSMakeRect(x - 4, y - 4, w + 8, h + 34), 11, 11)
                    srgb(0.07, 0.08, 0.11, 0.96).set()
                    card.fill()
                    label = Foundation.NSString.stringWithString_("●   Skydive  ·  Background")
                    label.drawAtPoint_withAttributes_((x + 9, y + h + 7), {
                        font_key: AppKit.NSFont.boldSystemFontOfSize_(12),
                        color_key: srgb(*ACCENT),
                    })
                    clipped = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        Foundation.NSMakeRect(x, y, w, h), 7, 7)
                    clipped.addClip()
                    image.drawInRect_(Foundation.NSMakeRect(x, y, w, h))
                return

            # Persistent guide/annotation marks (coordinates are top-left points).
            for mark in marks:
                shape = mark.get("shape")
                if shape == "point":
                    mx, my = float(mark.get("x", 0)), float(mark.get("y", 0))
                    ring = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                        Foundation.NSMakeRect(mx - 18, height - my - 18, 36, 36)
                    )
                    srgb(0, 0, 0, 0.55).set()
                    ring.setLineWidth_(6.0)
                    ring.stroke()
                    srgb(*ACCENT).set()
                    ring.setLineWidth_(3.0)
                    ring.stroke()
                elif shape in ("circle", "box"):
                    mx, my = float(mark.get("x", 0)), float(mark.get("y", 0))
                    mw, mh = float(mark.get("width", 0)), float(mark.get("height", 0))
                    rect = Foundation.NSMakeRect(mx, height - my - mh, mw, mh)
                    pad = 8.0
                    if shape == "circle":
                        rect = Foundation.NSMakeRect(
                            mx - pad, height - my - mh - pad, mw + pad * 2, mh + pad * 2
                        )
                        path = AppKit.NSBezierPath.bezierPathWithOvalInRect_(rect)
                    else:
                        path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 8, 8)
                    srgb(ACCENT[0], ACCENT[1], ACCENT[2], 0.12).set()
                    path.fill()
                    srgb(*ACCENT).set()
                    path.setLineWidth_(3.0)
                    path.stroke()
                elif shape == "arrow":
                    import math

                    x1, y1 = float(mark.get("x", 0)), float(mark.get("y", 0))
                    x2, y2 = float(mark.get("x2", 0)), float(mark.get("y2", 0))
                    vy1, vy2 = height - y1, height - y2
                    line = AppKit.NSBezierPath.bezierPath()
                    line.moveToPoint_((x1, vy1))
                    line.lineToPoint_((x2, vy2))
                    srgb(*ACCENT).set()
                    line.setLineWidth_(3.0)
                    line.stroke()
                    angle = math.atan2(vy2 - vy1, x2 - x1)
                    for delta in (2.65, -2.65):
                        ax = x2 + 16.0 * math.cos(angle + delta)
                        ay = vy2 + 16.0 * math.sin(angle + delta)
                        head = AppKit.NSBezierPath.bezierPath()
                        head.moveToPoint_((x2, vy2))
                        head.lineToPoint_((ax, ay))
                        srgb(*ACCENT).set()
                        head.setLineWidth_(3.0)
                        head.stroke()

            if highlight:
                hx, hy = highlight["x"], highlight["y"]
                hw, hh = highlight["width"], highlight["height"]
                r = Foundation.NSMakeRect(hx, height - hy - hh, hw, hh)
                path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(r, 8, 8)
                srgb(*ACCENT_DIM).set()
                path.fill()
                srgb(*ACCENT).set()
                path.setLineWidth_(2.5)
                path.stroke()

            if pointer:
                px, py = pointer
                cy = height - py
                ring = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                    Foundation.NSMakeRect(px - 17, cy - 17, 34, 34)
                )
                srgb(0, 0, 0, 0.55).set()
                ring.setLineWidth_(6.0)
                ring.stroke()
                srgb(*ACCENT).set()
                ring.setLineWidth_(3.0)
                ring.stroke()
                dot = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                    Foundation.NSMakeRect(px - 4, cy - 4, 8, 8)
                )
                srgb(*ACCENT).set()
                dot.fill()

            if note and note.get("text"):
                text = note["text"]
                font = AppKit.NSFont.systemFontOfSize_(14.0)
                attrs = {font_key: font, color_key: AppKit.NSColor.whiteColor()}
                ns = Foundation.NSString.alloc().initWithString_(text)
                measured = ns.boundingRectWithSize_options_attributes_((360.0, 4000.0), 1, attrs)
                tw = min(360.0, float(measured.size.width))
                th = float(measured.size.height)
                pad = 12.0
                bw = tw + pad * 2
                bh = th + pad * 2
                nx, ny = note["x"], note["y"]
                screen = note.get("screen", (0, 0, width, height))
                bx, by_top = note_origin(nx, ny, bw, bh, screen, highlight)
                by = height - by_top - bh
                box = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    Foundation.NSMakeRect(bx, by, bw, bh), 12, 12
                )
                srgb(0.07, 0.07, 0.09, 0.88).set()
                box.fill()
                srgb(ACCENT[0], ACCENT[1], ACCENT[2], 0.9).set()
                box.setLineWidth_(1.5)
                box.stroke()
                ns.drawInRect_withAttributes_(
                    Foundation.NSMakeRect(bx + pad, by + pad, tw, th), attrs
                )

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    screen = AppKit.NSScreen.screens()[0].frame()
    geometry = json.loads(sys.argv[2]) if len(sys.argv) > 2 else None
    if geometry:
        x, y, w, h = geometry
        screen = Foundation.NSMakeRect(x, screen.size.height - y - h, w, h)
    width = screen.size.width
    height = screen.size.height

    win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        screen, AppKit.NSWindowStyleMaskBorderless, AppKit.NSBackingStoreBuffered, False
    )
    win.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorNone)
    win.setOpaque_(False)
    win.setBackgroundColor_(AppKit.NSColor.clearColor())
    win.setHasShadow_(False)
    win.setIgnoresMouseEvents_(True)
    win.setReleasedWhenClosed_(False)
    win.setLevel_(1000)
    behavior = (
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorStationary
        | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
        | AppKit.NSWindowCollectionBehaviorIgnoresCycle
    )
    win.setCollectionBehavior_(behavior)

    view = HudView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, width, height))
    win.setContentView_(view)

    def call_view(selector: str) -> None:
        try:
            view.performSelectorOnMainThread_withObject_waitUntilDone_(selector, None, False)
        except Exception:
            pass

    def reader() -> None:
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "quit":
                    call_view("doQuit")
                    return
                if mtype == "hide":
                    call_view("doHide")
                    continue
                if mtype == "show":
                    call_view("doShow")
                    continue
                with lock:
                    if mtype == "clear":
                        state["pointer"] = None
                        state["note"] = None
                        state["highlight"] = None
                        state["marks"] = []
                        state["preview"] = None
                    elif mtype == "preview":
                        state["preview"] = base64.b64decode(msg["data"])
                    elif mtype == "marker":
                        shape = str(msg.get("shape", ""))
                        if shape in ("point", "circle", "box", "arrow"):
                            state["marks"].append(msg)
                            if len(state["marks"]) > 60:
                                state["marks"] = state["marks"][-60:]
                    elif mtype == "cursor":
                        state["pointer"] = (float(msg["x"]), float(msg["y"]))
                    elif mtype == "note":
                        state["note"] = msg
                    elif mtype == "highlight":
                        state["highlight"] = {
                            "x": float(msg["x"]),
                            "y": float(msg["y"]),
                            "width": float(msg["width"]),
                            "height": float(msg["height"]),
                        }
                call_view("refresh" if mtype == "clear" else "doShowRefresh")
        except Exception:
            pass
        call_view("doQuit")

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    app.run()
    return 0


if __name__ == "__main__":
    if "--serve" in sys.argv:
        sys.exit(_serve())
    print("Run this through skydive.py --hud; or launch the HUD server with --serve.")
