"""Single-window macOS background control using ScreenCaptureKit and Accessibility.

Use app-scoped hit testing and semantic control actions. Never activate a window,
post global input, or substitute a display screenshot when a control is missing.
"""

from __future__ import annotations

import io
from queue import Empty, Queue

import AppKit
import ApplicationServices as AX
import Quartz
import ScreenCaptureKit as SC
from PIL import Image

from background import BackgroundTarget
from errors import DirectError
from mac_apps import restricted_identity, validate_app_name
from safety import SafetyBlockedError


def _result(start):
    result = Queue(maxsize=1)
    start(lambda value, error: result.put((value, error)))
    try:
        value, error = result.get(timeout=5)
    except Empty:
        raise DirectError("Timed out capturing the background window.") from None
    if error or value is None:
        raise DirectError(f"Background window capture failed: {error}")
    return value


def _window(name):
    content = _result(
        lambda done: SC.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            True, True, done
        )
    )
    matches = []
    for window in content.windows():
        owner = window.owningApplication()
        if not owner or window.windowLayer() != 0:
            continue
        if str(owner.applicationName()).casefold() == name.casefold():
            if restricted_identity(str(owner.bundleIdentifier())):
                raise SafetyBlockedError("This background app is restricted.")
            matches.append(window)
    if len(matches) != 1:
        raise DirectError(f"Keep exactly one unminimized {name} window open. Found {len(matches)}.")
    return matches[0]


def _capture(window, width, height):
    target = SC.SCContentFilter.alloc().initWithDesktopIndependentWindow_(window)
    config = SC.SCStreamConfiguration.alloc().init()
    config.setWidth_(width)
    config.setHeight_(height)
    config.setShowsCursor_(False)
    config.setIgnoreShadowsSingleWindow_(True)
    image = _result(
        lambda done: SC.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
            target, config, done
        )
    )
    rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
    data = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
    return Image.open(io.BytesIO(bytes(data))).convert("RGB")


def _attr(element, key):
    error, value = AX.AXUIElementCopyAttributeValue(element, key, None)
    return None if error else value


def _set(element, key, value):
    if AX.AXUIElementSetAttributeValue(element, key, value):
        raise DirectError(f"This control does not support background editing of {key}.")


def _unpack(value, kind):
    if value is None:
        raise DirectError("Could not identify the target window bounds.")
    ok, pair = AX.AXValueGetValue(value, kind, None)
    if not ok:
        raise DirectError("Invalid Accessibility window bounds.")
    return tuple(round(x) for x in pair)


def _bounds(window):
    return (
        *_unpack(_attr(window, "AXPosition"), AX.kAXValueCGPointType),
        *_unpack(_attr(window, "AXSize"), AX.kAXValueCGSizeType),
    )


def _frame(window):
    frame = window.frame()
    return tuple(round(x) for x in (*frame.origin, *frame.size))


class BackgroundWindow(BackgroundTarget):
    def __init__(self, abort, name, image_format="jpeg", *, ui_only=False):
        if not validate_app_name(name):
            raise SafetyBlockedError("Choose an unrestricted app by its exact display name.")
        if not AX.AXIsProcessTrusted():
            raise DirectError("Background app control needs Accessibility for the host terminal.")
        self.name = name
        self.window_id = None
        if ui_only:
            apps = [app for app in AppKit.NSWorkspace.sharedWorkspace().runningApplications()
                    if str(app.localizedName()).casefold() == name.casefold()]
            if len(apps) != 1 or restricted_identity(str(apps[0].bundleIdentifier())):
                raise SafetyBlockedError("Select one running, unrestricted app.")
            self.pid = apps[0].processIdentifier()
        else:
            if not Quartz.CGPreflightScreenCaptureAccess():
                raise DirectError("Grant Screen Recording or use --observe ui.")
            AppKit.NSScreen.screens()
            window = _window(name)
            self.window_id = window.windowID()
            self.pid = window.owningApplication().processID()
            self.bounds = _frame(window)
        self.app = AX.AXUIElementCreateApplication(self.pid)
        candidates = [
            w
            for w in _attr(self.app, "AXWindows") or ()
            if not _attr(w, "AXMinimized") and (ui_only or _bounds(w) == self.bounds)
        ]
        if len(candidates) != 1:
            raise DirectError("Could not uniquely match the window to its Accessibility controls.")
        self.window = candidates[0]
        self.bounds = _bounds(self.window)
        self.editor = None
        super().__init__(abort, image_format, *self.bounds[2:])
        self._check()

    def _check(self):
        self.abort.check()
        front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if not front or front.processIdentifier() == self.pid:
            raise SafetyBlockedError(f"Switch away from {self.name} before running a background task.")
        if (
            _attr(self.window, "AXMinimized")
            or _bounds(self.window) != self.bounds
            or self.window not in (_attr(self.app, "AXWindows") or ())
        ):
            raise SafetyBlockedError("Background window changed. Restart with the intended window.")

    def _grab(self):
        self._check()
        if self.window_id is None:
            raise DirectError("UI-only sessions do not capture pixels.")
        window = _window(self.name)
        if (
            window.windowID() != self.window_id
            or window.owningApplication().processID() != self.pid
            or _frame(window) != self.bounds
        ):
            raise SafetyBlockedError("The original background window is no longer available.")
        image = _capture(window, self.point_width, self.point_height)
        self._check()
        if image.size != self.bounds[2:]:
            raise DirectError("Background capture size changed.")
        return image

    def move(self, x, y):
        self._check()
        super().move(x, y)

    def _hit(self, x, y):
        self.move(x, y)
        error, element = AX.AXUIElementCopyElementAtPosition(
            self.app, self.bounds[0] + x, self.bounds[1] + y, None
        )
        if error or not element or _attr(element, "AXWindow") != self.window:
            raise DirectError("No accessible control in the selected window at this point.")
        return element

    def click(self, x, y, button="left", count=1, keys=None):
        if button != "left" or count != 1 or keys:
            raise DirectError("Background apps support single left clicks only.")
        self.editor = None
        element = self._hit(x, y)
        for _ in range(8):
            if not element or element == self.window:
                break
            role = _attr(element, "AXRole")
            if role in ("AXTextField", "AXTextArea", "AXComboBox"):
                if _attr(element, "AXSubrole") == "AXSecureTextField":
                    raise SafetyBlockedError("Secure fields cannot be edited in the background.")
                error, writable = AX.AXUIElementIsAttributeSettable(element, "AXSelectedText", None)
                if not error and writable:
                    self.editor = element
                    return
                break
            error, names = AX.AXUIElementCopyActionNames(element, None)
            if not error and "AXPress" in (names or ()):
                self._check()
                if AX.AXUIElementPerformAction(element, "AXPress"):
                    raise DirectError("This control rejected the background press.")
                return
            element = _attr(element, "AXParent")
        raise DirectError("This control does not expose a background press or text action.")

    def _editor(self):
        self._check()
        if self.editor is None or _attr(self.editor, "AXWindow") != self.window:
            raise DirectError("Click an editable text field in the background window first.")
        return self.editor

    def type_text(self, text):
        _set(self._editor(), "AXSelectedText", text)

    def keypress(self, keys):
        names = [str(k).upper() for k in keys]
        if len(names) == 2 and names[0] in ("CMD", "COMMAND", "META") and names[1] == "A":
            editor = self._editor()
            length = _attr(editor, "AXNumberOfCharacters")
            if length is not None:
                _set(
                    editor,
                    "AXSelectedTextRange",
                    AX.AXValueCreate(AX.kAXValueCFRangeType, (0, int(length))),
                )
                return
        raise DirectError("Background app keys support Cmd+A in editable fields only.")

    def scroll(self, x, y, scroll_x, scroll_y, keys=None):
        if keys or (scroll_x and scroll_y):
            raise DirectError("Background apps can scroll one axis at a time without modifiers.")
        if not scroll_x and not scroll_y:
            return
        element = self._hit(x, y)
        axis = "AXVerticalScrollBar" if scroll_y else "AXHorizontalScrollBar"
        for _ in range(16):
            if not element or element == self.window:
                break
            bar = _attr(element, axis)
            if bar:
                value = _attr(bar, "AXValue")
                if value is not None:
                    self._check()
                    delta = 0.1 if (scroll_y or scroll_x) > 0 else -0.1
                    _set(bar, "AXValue", min(1.0, max(0.0, float(value) + delta)))
                    return
            element = _attr(element, "AXParent")
        raise DirectError("No accessible scroll bar at this point.")

    def drag(self, path, keys=None):
        raise DirectError("Background Mac app controls do not support dragging.")
