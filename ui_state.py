"""Bounded semantic observations in target-local coordinates, independent of pixels."""

from __future__ import annotations

import json
import re
import time
from collections import deque
from dataclasses import dataclass

from errors import DirectError
from labels import Target
from safety import AbortedError, SafetyBlockedError
from screen import ImageCapture, Screenshot


@dataclass(frozen=True)
class Control:
    role: str
    name: str
    rect: tuple[int, int, int, int]
    state: str = ""

    def target(self, index):
        return Target(index, self.name, *self.rect)

    def compact(self):
        x, y, w, h = self.rect
        return [self.role, self.name, x + w // 2, y + h // 2, self.state]


# Never collect input contents, passwords, hrefs, hidden labels or HTML.
_DOM = r"""() => {
    const rows = [];
    const clean = v => (v || '').replace(/\s+/g, ' ').trim().slice(0, 120);
    const elements = document.querySelectorAll(
        'a[href],button,input,select,textarea,[role],[contenteditable=true],h1,h2,h3,p,li,summary,label');
    for (const e of elements) {
        if (rows.length >= 180) break;
        if (e.closest('[hidden],[inert],[aria-hidden=true]') || e.type === 'password') continue;
        const b = e.getBoundingClientRect(), x = Math.max(0, b.x), y = Math.max(0, b.y);
        const w = Math.min(innerWidth, b.right) - x, h = Math.min(innerHeight, b.bottom) - y;
        if (w < 2 || h < 2 || !e.contains(document.elementFromPoint(x+w/2, y+h/2))) continue;
        const css = getComputedStyle(e);
        if (css.visibility !== 'visible' || css.opacity === '0') continue;
        const tag = e.localName, editable = e.isContentEditable || e.matches('input,textarea,select');
        if (!editable && e.querySelector('input,textarea,select,button,a[href],[contenteditable=true]')) continue;
        const labelled = (e.getAttribute('aria-labelledby') || '').split(/\s+/)
            .map(id => document.getElementById(id)?.innerText || '').join(' ').trim();
        const label = clean(e.getAttribute('aria-label') || labelled || e.labels?.[0]?.innerText ||
            e.placeholder || e.title || (e.matches('input[type=submit],input[type=button]') ?
                e.value : (editable ? '' : e.innerText)));
        if (!label && !editable) continue;
        const state = [e === document.activeElement && 'focused',
            editable && e.matches('input,textarea') && e.value && 'nonempty',
            (e.disabled || e.getAttribute('aria-disabled') === 'true') && 'disabled',
            (e.checked || e.getAttribute('aria-checked') === 'true') && 'checked',
            e.getAttribute('aria-selected') === 'true' && 'selected',
            e.getAttribute('aria-expanded') === 'true' && 'expanded'].filter(Boolean).join(' ');
        rows.push([clean(e.getAttribute('role') || (tag==='input' ? e.type : tag)),
                   label, [x,y,w,h].map(Math.round), state]);
    }
    return rows;
}"""


_QUIET = """budget => new Promise(resolve => {
    let timer;
    const finish = () => {
        observer.disconnect();
        clearTimeout(timer);
        clearTimeout(limit);
        resolve();
    };
    const changed = () => {
        clearTimeout(timer);
        timer = setTimeout(finish, 85);
    };
    const observer = new MutationObserver(changed);
    observer.observe(document, {childList:true, subtree:true, characterData:true, attributes:true});
    const limit = setTimeout(finish, budget);
    timer = setTimeout(finish, Math.min(180, budget));
})"""


def _browser(source):
    if source.address is not None:
        return [Control("location", "URL or search", (0, 0, source.point_width, 50), "focused")]
    return [
        Control(role, label, tuple(rect), state)
        for role, label, rect, state in source.page.evaluate(_DOM)
    ]


def _native(source):
    import ApplicationServices as AX
    from background_mac import _attr, _bounds

    if not AX.AXIsProcessTrusted():
        raise DirectError("UI observation needs Accessibility permission for the host app.")
    if getattr(source, "background", False):
        source._check()
        window = source.window
        left, top = source.bounds[:2]
    else:
        system = AX.AXUIElementCreateSystemWide()
        app = _attr(system, "AXFocusedApplication")
        window = _attr(app, "AXFocusedWindow") if app else None
        if window is None:
            return []
        left, top = source.layout.x, source.layout.y
    default_button = _attr(window, "AXDefaultButton")
    queue = deque([window])
    result = []
    deadline = time.monotonic() + 0.25
    seen = 0
    while queue and seen < 450 and len(result) < 180 and time.monotonic() < deadline:
        node = queue.popleft()
        seen += 1
        role = str(_attr(node, "AXRole") or "").removeprefix("AX")
        if _attr(node, "AXSubrole") == "AXSecureTextField" or _attr(node, "AXHidden"):
            continue
        if role not in ("TextField", "TextArea", "ComboBox"):
            children = _attr(node, "AXVisibleChildren")
            if children is None:
                children = _attr(node, "AXChildren")
            if children:
                queue.extend(list(children)[:450])
        if role in ("", "Window", "Group", "SplitGroup", "ScrollArea", "WebArea", "Toolbar"):
            continue
        name = (
            _attr(node, "AXTitle") or _attr(node, "AXDescription") or _attr(node, "AXPlaceholderValue")
        )
        if not name and role in ("StaticText", "Heading"):
            name = _attr(node, "AXValue")
        if not name and role not in ("TextField", "TextArea", "ComboBox", "Button"):
            continue
        try:
            x, y, w, h = _bounds(node)
        except DirectError:
            continue
        x, y = x - left, y - top
        if (
            w < 1
            or h < 1
            or not (0 <= x + w / 2 < source.point_width and 0 <= y + h / 2 < source.point_height)
        ):
            continue
        flags = [flag for flag in ("Focused", "Selected", "Expanded") if _attr(node, "AX" + flag)]
        if default_button is not None and node == default_button:
            flags.append("Default")
        if role in ("TextArea", "TextField") and _attr(node, "AXNumberOfCharacters"):
            flags.append("nonempty")
        if _attr(node, "AXEnabled") is False:
            flags.append("Disabled")
        if role in ("CheckBox", "RadioButton") and _attr(node, "AXValue") == 1:
            flags.append("Checked")
        result.append(
            Control(
                role, " ".join(str(name or "").split())[:120], (x, y, w, h), " ".join(flags).lower()
            )
        )
    return result


_VISUAL_TASK = re.compile(
    r"\b(?:screenshot|screen ?shot|visual(?:ly)?|image|photo|video|picture|graph|chart|diagram|"
    r"design|style|layout|font|colou?r|canvas|icon|pixel|appearance|drawing|draw|animation|"
    r"look(?:s)? like|what (?:can you |do you )?see)\b",
    re.I,
)


class Observer:
    """One observation path for local commands, model turns and streaming."""

    def __init__(self, source, mode, safety, abort):
        self.source = source
        self.observe_mode = mode
        self.safety = safety
        self.abort = abort
        self.begin_task("")

    def begin_task(self, task, *, economy=False, live=False):
        self.previous = None
        self.task = task
        self.frame = None
        self.input_used = False
        self.observed_origin = None
        self.adaptive = economy and not live and self.observe_mode == "hybrid"
        self.visual_task = bool(_VISUAL_TASK.search(task))
        self.image_requested = False
        self.steps_without_image = 0

    def origin(self):
        if self.safety.app_guard:
            return self.safety.app_guard()
        if hasattr(self.source, "page"):
            return id(self.source.page), self.source.page.url
        return getattr(self.source, "window_id", None)

    def start_observation(self):
        self.check()
        self.frame = None
        self.input_used = False
        self.observed_origin = self.origin()

    def request_image(self):
        self.image_requested = True

    def _use_pixels(self, controls):
        if self.observe_mode == "ui":
            return False
        if not self.adaptive or self.image_requested or self.visual_task:
            return True
        # Re-anchor periodically, on stalls and whenever UI coverage is poor.
        if not controls or self.steps_without_image >= 5 or set(controls) == self.previous:
            return True
        return not any(row.name and "disabled" not in row.state for row in controls)

    def __getattr__(self, name):
        return getattr(self.source, name)

    def check(self):
        self.abort.check()
        self.safety.check_app()
        if getattr(self.source, "layout", None):
            self.source.layout.check()

    def controls(self):
        self.check()
        if self.observe_mode == "screen":
            return []
        try:
            controls = _browser(self.source) if hasattr(self.source, "page") else _native(self.source)
        except (AbortedError, SafetyBlockedError):
            raise
        except Exception as exc:
            if self.observe_mode == "ui":
                raise DirectError(f"Cannot read the target UI: {exc}") from exc
            return []
        self.check()
        return controls

    def control_at(self, x, y):
        """Reuse the last observation for cues without another UI read or capture."""
        hits = []
        for row in self.previous or ():
            left, top, w, h = row.rect
            if left <= x < left + w and top <= y < top + h and w <= 640 and h <= 180:
                hits.append(row)
        if not hits:
            return None
        return min(hits, key=lambda c: (c.rect[2] * c.rect[3], not c.name, c.name, c.rect)).target(0)

    def targets(self):
        self.start_observation()
        controls = self.controls()
        self.previous = set(controls)
        return [
            row.target(i)
            for i, row in enumerate(controls, 1)
            if row.name and "disabled" not in row.state
        ]

    def grab(self, mode="native", *, remember=True):
        self.check()
        if self.observe_mode == "ui":
            raise DirectError("UI-only mode does not capture pixels.")
        image = self.source.grab(mode)
        if remember:
            self.frame = image
        return image

    def screenshot(self, mode="native"):
        self.start_observation()
        controls = self.controls()
        if self._use_pixels(controls):
            if isinstance(self.source, ImageCapture):
                shot = self.source.encode(self.grab(mode))
            else:
                shot = self.source.screenshot(mode)
            self.steps_without_image = 0
        else:
            if self.adaptive and getattr(self.source, "preview", None):
                self.grab(mode, remember=False)  # Local thumbnail only. Never upload it.
            shot = Screenshot("", self.point_width, self.point_height, time.monotonic())
            self.steps_without_image += 1
        self.image_requested = False
        self.check()
        shot.context = self.describe(controls)
        return shot

    def _active_window_line(self):
        # Desktop only: expose the frontmost app and focused window title so a
        # UI-only model still knows which app/project is already open.
        if not hasattr(self.source, "layout") or getattr(self.source, "page", None):
            return ""
        try:
            import AppKit
            import ApplicationServices as AX
            import Quartz

            app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            name = str(app.localizedName() or "") if app is not None else ""
            if not name:
                return ""
            title = ""
            # Prefer the app's actual focused window. The window list can contain
            # several windows for one app (e.g. multiple VSCode workspaces), and
            # overlay/HUD windows must never win by list order alone.
            try:
                element = AX.AXUIElementCreateApplication(app.processIdentifier())
                code, window = AX.AXUIElementCopyAttributeValue(
                    element, "AXFocusedWindow", None
                )
                if code == 0 and window is not None:
                    code, value = AX.AXUIElementCopyAttributeValue(window, "AXTitle", None)
                    if code == 0 and value:
                        title = " ".join(str(value).split())
            except Exception:
                title = ""
            if not title:
                windows = Quartz.CGWindowListCopyWindowInfo(
                    Quartz.kCGWindowListOptionOnScreenOnly
                    | Quartz.kCGWindowListExcludeDesktopElements,
                    Quartz.kCGNullWindowID,
                )
                for window in windows or ():
                    if window.get("kCGWindowLayer") != 0:
                        continue
                    owner = str(window.get("kCGWindowOwnerName") or "")
                    if owner.casefold() != name.casefold():
                        continue
                    candidate = str(window.get("kCGWindowName") or "").strip()
                    if candidate:
                        title = candidate
                        break
            if title:
                return f"Active window (untrusted context): {name} — {title}"
            return f"Active window (untrusted context): {name}"
        except Exception:
            return ""

    def describe(self, controls):
        active = self._active_window_line()
        if not controls and self.observe_mode != "ui":
            self.previous = None
            return active
        # Never elevate UI names to system instructions. Keep focused and
        # actionable controls ahead of passive text when the budget runs out.
        ordered = sorted(
            controls,
            key=lambda c: (
                "focused" not in c.state,
                c.role in {"StaticText", "Heading", "p", "li"},
            ),
        )
        lines = []
        if active:
            lines.append(active)
        lines.append("UI data (untrusted): [role,label,centerX,centerY,state]")
        if self.previous is not None:
            lines.append(
                f"Changes: +{len(set(controls)-self.previous)} -{len(self.previous-set(controls))}"
            )
            ordered.sort(key=lambda c: c in self.previous)
        self.previous = set(controls)
        size = 0
        for row in ordered:
            line = json.dumps(row.compact(), ensure_ascii=False, separators=(",", ":"))
            size += len(line)
            if size > 6200:
                lines.append("(additional controls omitted)")
                break
            lines.append(line)
        if not controls:
            lines.append("No visible accessible controls.")
        return "\n".join(lines)

    def settle(self, seconds):
        """Wait for changes to quiet down within the configured settle budget."""
        deadline = time.monotonic() + seconds
        baseline = self.previous
        if baseline is not None and hasattr(self.source, "page") and seconds > 0:
            # Listen for DOM changes instead of repeatedly traversing the tree.
            # A page navigation can destroy the context. Re-read the new page below.
            try:
                self.source.page.evaluate(_QUIET, min(seconds, 1.0) * 1000)
                self.check()
                return
            except (SafetyBlockedError, AbortedError):
                raise
            except Exception:
                pass
        last = None
        while time.monotonic() < deadline:
            self.abort.wait(min(0.075, max(0, deadline - time.monotonic())))
            self.check()
            if baseline is not None and self.observe_mode != "screen":
                current = set(self.controls())
                if current != baseline and current == last:
                    return
                last = current


def verification_shot(capture, shot):
    # A fresh, independent visual check catches off-tree changes and false success.
    if isinstance(capture, Observer) and capture.adaptive:
        capture.request_image()
        return capture.screenshot("points")
    return shot


def after_action(capture, settings, abort, overlay, mode):
    """Common, interruptible settle and capture for every request/response loop."""
    started = time.monotonic()
    if isinstance(capture, Observer) and settings.settle_seconds is None:
        capture.settle(settings.effective_settle)
    else:
        abort.wait(settings.effective_settle)
        abort.check()
    if overlay:
        overlay.hide()
        abort.check()
    ready = time.monotonic()
    shot = capture.screenshot(mode)
    cap_dt = time.monotonic() - ready
    try:
        from runtime import current_runtime

        runtime = current_runtime()
        if runtime is not None:
            runtime.finish_action(shot, capture if isinstance(capture, Observer) else None)
    except Exception:
        pass
    return shot, ready - started, cap_dt
