"""Floating Skydive-style command bar with global hotkey, text input and voice.

Main process uses ``CommandBar`` (JSON lines over stdin/stdout). The GUI lives
in a child process launched with ``--serve``: a top-center pill window that is
always on top, accepts commands, and shows live agent status while running.

Protocol (bar -> main, one JSON per line on stdout):
    {"event": "submit", "text": "..."}
    {"event": "interrupt", "text": "..."}
    {"event": "stop"}
    {"event": "next"}
    {"event": "approval", "approved": true}
    {"event": "voice", "wav_base64": "..."}
    {"event": "quit"}
Protocol (main -> bar, on stdin):
    {"cmd": "status", "state": "idle|thinking|acting|guide|approval|done|error|stopped", "text": "..."}
    {"cmd": "quit"}
"""

from __future__ import annotations

import base64
import io
import json
import os
import queue
import subprocess
import sys
import threading
import wave

HOTKEY = "<ctrl>+<alt>+<space>"
HOTKEY_LABEL = "⌃⌥Space"


def bar_ignore_rect(screen_width: float) -> tuple[float, float, float, float]:
    """Screen region (top-left origin, points) covered by the bar pill.

    Real mouse activity inside this region is bar interaction, not a takeover.
    """
    bar_w = 566.0
    left = (screen_width - bar_w) / 2.0 - 24.0
    right = (screen_width + bar_w) / 2.0 + 24.0
    return (left, 16.0, right, 190.0)


def _helper_command(extra: list[str]) -> list[str]:
    """Spawn this helper as a Python script or as a frozen app subcommand."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--skydive-helper", "bar", *extra]
    return [sys.executable, os.path.abspath(__file__), *extra]


class CommandBar:
    """Client used by the main process to spawn and talk to the bar GUI."""

    def __init__(self, enabled: bool = True, target: str = "") -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.enabled = False
        self.abort = None
        self.auto_approve = False
        self.can_pause = False
        self.review_id = 0
        self.memory_status = ""
        # Optional callback(msg)->bool used by the orchestrator to consume new
        # user input asynchronously while a task is already running.
        self.listener = None
        self._queue: "queue.Queue[dict]" = queue.Queue()
        if not enabled:
            return
        try:
            self._proc = subprocess.Popen(
                _helper_command(["--serve", target]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            self.enabled = True
            threading.Thread(target=self._reader, daemon=True).start()
        except Exception as exc:
            print(f"[bar] disabled: {exc}")
            self.enabled = False

    def _reader(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("event") == "pause" and self.abort is not None:
                    self.abort.takeover("Pause button")
                    continue
                if msg.get("event") == "stop" and self.abort is not None:
                    self.abort.abort("Stop button")
                listener = self.listener
                if (
                    listener is not None
                    and msg.get("event") in ("submit", "interrupt", "voice")
                ):
                    try:
                        if listener(msg):
                            continue
                    except Exception:
                        pass
                self._queue.put(msg)
        except Exception:
            pass
        if self.abort is not None:
            self.abort.abort("Command bar closed")
        self._queue.put({"event": "eof"})

    def set_abort(self, abort) -> None:
        self.abort = abort

    def send(self, payload: dict) -> None:
        if not self.enabled or self._proc is None or self._proc.poll() is not None:
            return
        try:
            with self._lock:
                if self._proc.stdin is not None:
                    self._proc.stdin.write(json.dumps(payload) + "\n")
                    self._proc.stdin.flush()
        except Exception:
            self.enabled = False

    def status(self, state: str, text: str = "") -> int:
        if state == "approval":
            self.review_id += 1
        self.send({"cmd": "status", "state": state, "text": text, "auto": self.auto_approve,
                   "memory": self.memory_status, "can_pause": self.can_pause,
                   "review_id": self.review_id})
        return self.review_id

    def next_event(self) -> dict:
        return self._queue.get()

    def next_event_timeout(self, timeout: float) -> dict | None:
        try:
            event = self._queue.get(timeout=timeout)
            if event.get("event") == "eof":
                self._queue.put(event)  # Also end the outer command loop.
            return event
        except queue.Empty:
            return None

    def close(self) -> None:
        proc, self._proc = self._proc, None
        self.enabled = False
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass


def _serve() -> int:
    import AppKit
    import Foundation
    import Quartz
    from PyObjCTools import AppHelper

    width = 566.0
    idle_h = 56.0
    busy_h = 98.0
    top_margin = 48.0
    accent = (1.0, 0.58, 0.16)
    ok_color = (0.36, 0.85, 0.48)
    err_color = (1.0, 0.42, 0.36)

    state: dict = {"status": "idle", "gen": 0, "listening": False}
    ui: dict = {}
    rec: dict = {"stream": None, "frames": [], "active": False}

    def srgb(r: float, g: float, b: float, a: float = 1.0):
        return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, a)

    def emit(payload: dict) -> None:
        try:
            print(json.dumps(payload), flush=True)
        except Exception:
            pass

    class PillPanel(AppKit.NSPanel):
        def canBecomeKeyWindow(self):
            return True

        def canBecomeMainWindow(self):
            return True

    class Controller(AppKit.NSObject):
        def onAppActivated_(self, note):
            try:
                info = note.userInfo()
                activated = info.get(AppKit.NSWorkspaceApplicationKey) if info else None
                if activated is not None and activated.processIdentifier() != os.getpid():
                    state["last_pid"] = int(activated.processIdentifier())
            except Exception:
                pass

        def onRun_(self, sender):
            st = state["status"]
            if st == "paused":
                resume_from_field()
            elif st == "guide":
                if app.isActive():
                    restore_prev_app()
                apply_status({"state": "thinking", "text": "Checking the next step…"})
                emit({"event": "next"})
            elif st == "approval":
                if app.isActive():
                    restore_prev_app()
                apply_status({"state": "thinking", "text": "Approved — continuing…"})
                emit({"event": "approval", "approved": True, "review_id": state.get("review_id")})
            elif st == "listening":
                stop_recording()
            elif st in ("thinking", "acting", "running"):
                emit({"event": "stop"})
                apply_status({"state": "stopped", "text": "Stopping…"})
                if target and app.isActive():
                    restore_prev_app()
            else:
                submit_from_field()

        def onDeny_(self, sender):
            if state["status"] in ("thinking", "acting", "running") and state.get("can_pause"):
                emit({"event": "pause"})
                apply_status({"state": "thinking", "text": "Pausing…", "can_pause": False})
                if app.isActive():
                    restore_prev_app()
            elif state["status"] == "paused":
                field.setStringValue_("")
                emit({"event": "stop"})
                apply_status({"state": "stopped", "text": "Stopped"})
                if app.isActive():
                    restore_prev_app()
            elif state["status"] == "guide":
                emit({"event": "stop"})
                apply_status({"state": "stopped", "text": "Walkthrough stopped"})
                if app.isActive():
                    restore_prev_app()
            elif state["status"] == "approval":
                emit({"event": "approval", "approved": False, "review_id": state.get("review_id")})
                apply_status({"state": "stopped", "text": "Declined"})
                if target and app.isActive():
                    restore_prev_app()

        def onMic_(self, sender):
            if rec["active"]:
                stop_recording()
            else:
                start_recording()

    class CommandField(AppKit.NSTextField):
        def acceptsFirstMouse_(self, event):
            return True

        def keyDown_(self, event):
            code = event.keyCode()
            if code in (36, 76):  # Return / keypad Enter
                submit_from_field()
                return
            if code == 53:  # Esc
                unfocus()
                return
            AppKit.NSTextField.keyDown_(self, event)

    controller = Controller.alloc().init()
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    # Minimal main menu so standard key equivalents (Cmd+C/V/X/A, Cmd+Q) work
    # in the text field even though the app is an accessory without a Dock icon.
    main_menu = AppKit.NSMenu.alloc().init()
    app_item = AppKit.NSMenuItem.alloc().init()
    app_menu = AppKit.NSMenu.alloc().init()
    app_menu.addItemWithTitle_action_keyEquivalent_("Quit Skydive Bar", "terminate:", "q")
    app_item.setSubmenu_(app_menu)
    main_menu.addItem_(app_item)
    edit_item = AppKit.NSMenuItem.alloc().init()
    edit_menu = AppKit.NSMenu.alloc().initWithTitle_("Edit")
    for title, action_name, key_equiv in (
        ("Cut", "cut:", "x"),
        ("Copy", "copy:", "c"),
        ("Paste", "paste:", "v"),
        ("Select All", "selectAll:", "a"),
    ):
        edit_menu.addItemWithTitle_action_keyEquivalent_(title, action_name, key_equiv)
    edit_item.setSubmenu_(edit_menu)
    main_menu.addItem_(edit_item)
    app.setMainMenu_(main_menu)

    screen = AppKit.NSScreen.mainScreen().frame()
    screen_w = screen.size.width
    screen_h = screen.size.height
    init_x = round((screen_w - width) / 2.0)
    init_y = screen_h - top_margin - idle_h

    # A regular borderless panel (not non-activating): clicking it activates our
    # accessory app so keyboard input reaches the field, then focus is returned
    # to the previous app after submit via restore_prev_app().
    style = AppKit.NSWindowStyleMaskBorderless
    panel = PillPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        Foundation.NSMakeRect(init_x, init_y, width, idle_h),
        style,
        AppKit.NSBackingStoreBuffered,
        False,
    )
    panel.setLevel_(1002)
    panel.setOpaque_(False)
    panel.setBackgroundColor_(AppKit.NSColor.clearColor())
    panel.setHasShadow_(True)
    panel.setMovableByWindowBackground_(True)
    panel.setHidesOnDeactivate_(False)
    panel.setReleasedWhenClosed_(False)
    panel.setBecomesKeyOnlyIfNeeded_(False)
    if not os.environ.get("SKYDIVE_BAR_CAPTURABLE"):
        # NSWindowSharingNone hides the pill from CGWindowListCreateImage / screen captures,
        # so the agent never sees its own bar in screenshots.
        panel.setSharingType_(AppKit.NSWindowSharingNone)
    panel.setCollectionBehavior_(
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorStationary
        | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
        | AppKit.NSWindowCollectionBehaviorIgnoresCycle
    )

    content = AppKit.NSVisualEffectView.alloc().initWithFrame_(
        Foundation.NSMakeRect(0, 0, width, idle_h)
    )
    content.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
    content.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
    content.setState_(AppKit.NSVisualEffectStateActive)
    content.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameDarkAqua))
    content.setWantsLayer_(True)
    layer = content.layer()
    layer.setCornerRadius_(idle_h / 2.0)
    layer.setMasksToBounds_(True)
    layer.setBorderWidth_(1.0)
    layer.setBorderColor_(srgb(1, 1, 1, 0.14).CGColor())
    panel.setContentView_(content)

    field = CommandField.alloc().initWithFrame_(
        Foundation.NSMakeRect(24, 15, 414, 26)
    )
    field.setBezeled_(False)
    field.setDrawsBackground_(False)
    field.setEditable_(True)
    field.setSelectable_(True)
    field.setFocusRingType_(AppKit.NSFocusRingTypeNone)
    field.setFont_(AppKit.NSFont.systemFontOfSize_(16.0))
    field.setTextColor_(AppKit.NSColor.whiteColor())
    target = sys.argv[2] if len(sys.argv) > 2 else ""
    placeholder = f"Background · {target}" if target else "Ask Skydive"
    hotkey_enabled = not target or Quartz.CGPreflightListenEventAccess()
    shortcut = f"   {HOTKEY_LABEL}" if hotkey_enabled else ""
    field.setPlaceholderString_(f"{placeholder}…{shortcut}")
    content.addSubview_(field)

    mic_btn = AppKit.NSButton.alloc().initWithFrame_(
        Foundation.NSMakeRect(442, 12, 40, 32)
    )
    mic_btn.setBordered_(False)
    mic_btn.setTitle_("🎤")
    mic_btn.setFont_(AppKit.NSFont.systemFontOfSize_(18.0))
    mic_btn.setTarget_(controller)
    mic_btn.setAction_("onMic:")
    mic_btn.setToolTip_("Push to talk")
    content.addSubview_(mic_btn)

    run_btn = AppKit.NSButton.alloc().initWithFrame_(
        Foundation.NSMakeRect(486, 12, 58, 32)
    )
    run_btn.setTitle_("Run")
    run_btn.setBezelStyle_(AppKit.NSBezelStyleRounded)
    run_btn.setFont_(AppKit.NSFont.systemFontOfSize_(13.0))
    run_btn.setTarget_(controller)
    run_btn.setAction_("onRun:")
    content.addSubview_(run_btn)

    deny_btn = AppKit.NSButton.alloc().initWithFrame_(
        Foundation.NSMakeRect(400, 12, 64, 32)
    )
    deny_btn.setTitle_("Deny")
    deny_btn.setBezelStyle_(AppKit.NSBezelStyleRounded)
    deny_btn.setFont_(AppKit.NSFont.systemFontOfSize_(12.0))
    deny_btn.setTarget_(controller)
    deny_btn.setAction_("onDeny:")
    deny_btn.setHidden_(True)
    content.addSubview_(deny_btn)

    auto_label = AppKit.NSTextField.labelWithString_("AUTO")
    auto_label.setFont_(AppKit.NSFont.boldSystemFontOfSize_(12))
    auto_label.setTextColor_(srgb(*accent))
    auto_label.setToolTip_("Routine input runs automatically. Type /mode review to switch back.")
    content.addSubview_(auto_label)

    status_label = AppKit.NSTextField.labelWithString_("")
    status_label.setFrame_(Foundation.NSMakeRect(26, 18, width - 52, 18))
    status_label.setFont_(AppKit.NSFont.systemFontOfSize_(13.0))
    status_label.setTextColor_(srgb(*accent))
    status_label.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
    status_label.setUsesSingleLineMode_(True)
    status_label.setHidden_(True)
    content.addSubview_(status_label)

    def layout(height: float) -> None:
        frame = panel.frame()
        top = frame.origin.y + frame.size.height
        x = frame.origin.x
        panel.setFrame_display_(Foundation.NSMakeRect(x, top - height, width, height), True)
        content.setFrame_(Foundation.NSMakeRect(0, 0, width, height))
        layer.setCornerRadius_(height / 2.0)
        busy = height > idle_h + 1
        field_y = (height - 12 - 26) if busy else 15
        btn_y = field_y - 3
        auto = state.get("auto", False) and state["status"] != "guide"
        auto_label.setHidden_(not auto)
        auto_label.setFrame_(Foundation.NSMakeRect(24, field_y + 5, 46, 18))
        offset = 50 if auto else 0
        status_label.setFrame_(Foundation.NSMakeRect(26, 18, width - 52, 18))
        pausable = state.get("can_pause") and state["status"] in ("thinking", "acting", "running")
        if state["status"] in ("approval", "guide", "paused") or pausable:
            if pausable:
                deny_btn.setTitle_("Pause")
            field.setFrame_(Foundation.NSMakeRect(24 + offset, field_y, 366 - offset, 26))
            mic_btn.setHidden_(True)
            deny_btn.setHidden_(False)
            deny_btn.setFrame_(Foundation.NSMakeRect(400, btn_y, 64, 32))
            run_btn.setFrame_(Foundation.NSMakeRect(470, btn_y, 74, 32))
        else:
            field.setFrame_(Foundation.NSMakeRect(24 + offset, field_y, 414 - offset, 26))
            mic_btn.setHidden_(False)
            deny_btn.setHidden_(True)
            mic_btn.setFrame_(Foundation.NSMakeRect(442, btn_y, 40, 32))
            run_btn.setFrame_(Foundation.NSMakeRect(486, btn_y, 58, 32))
        if busy:
            status_label.setHidden_(False)
        else:
            status_label.setHidden_(True)

    ws = AppKit.NSWorkspace.sharedWorkspace()
    front = ws.frontmostApplication()
    if front is not None and front.processIdentifier() != os.getpid():
        state["last_pid"] = int(front.processIdentifier())
    try:
        ws.notificationCenter().addObserver_selector_name_object_(
            controller, "onAppActivated:", AppKit.NSWorkspaceDidActivateApplicationNotification, None
        )
    except Exception:
        pass

    def restore_prev_app() -> None:
        pid = state.get("last_pid")
        if not pid:
            return
        prev = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
        if prev is not None:
            try:
                prev.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
            except Exception:
                pass

    def focus_input() -> None:
        if rec["active"]:
            return
        try:
            cur = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if cur is not None and cur.processIdentifier() != os.getpid():
                state["last_pid"] = int(cur.processIdentifier())
            app.activateIgnoringOtherApps_(True)
            panel.makeKeyAndOrderFront_(None)
            panel.makeFirstResponder_(field)
        except Exception:
            pass

    def unfocus() -> None:
        try:
            panel.makeFirstResponder_(None)
            field.setStringValue_("")
        except Exception:
            pass
        restore_prev_app()

    def resume_from_field():
        correction = str(field.stringValue()).strip()
        field.setStringValue_("")
        if app.isActive():
            restore_prev_app()
        apply_status({"state": "thinking", "text": "Checking current screen…", "can_pause": False})
        emit({"event": "resume", "text": correction})

    def submit_from_field() -> None:
        if state["status"] == "paused":
            resume_from_field()
            return
        text = str(field.stringValue()).strip()
        if state["status"] in ("thinking", "acting", "running"):
            if not text:
                return
            field.setStringValue_("")
            restore_prev_app()
            apply_status({"state": "thinking", "text": "Interrupting: " + text[:70]})
            emit({"event": "interrupt", "text": text})
            return
        if state["status"] in ("listening", "approval", "guide"):
            return
        if not text:
            return
        field.setStringValue_("")
        restore_prev_app()
        apply_status({"state": "thinking", "text": "Starting…"})
        emit({"event": "submit", "text": text})

    def revert_if_current(gen: int) -> None:
        if state["gen"] == gen and state["status"] in ("done", "error", "stopped"):
            apply_status({"state": "idle"})

    def apply_status(msg: dict) -> None:
        st = str(msg.get("state", "idle"))
        text = str(msg.get("text", "") or "")
        state["gen"] += 1
        gen = state["gen"]
        state["status"] = st
        if "review_id" in msg:
            state["review_id"] = msg["review_id"]
        if "can_pause" in msg:
            state["can_pause"] = msg["can_pause"]
        if "auto" in msg:
            state["auto"] = msg["auto"]
        if "memory" in msg:
            state["memory"] = msg["memory"]
        memory = state.get("memory", "")
        hint = f"{placeholder} · {memory}" if memory else f"{placeholder}…{shortcut}"
        field.setPlaceholderString_("Do this step, then choose Next" if st == "guide" else hint)
        field.setToolTip_(f"{placeholder}{shortcut}  ·  /memory for context controls" if memory else hint)

        if st == "paused":
            field.setEditable_(True)
            field.setTextColor_(AppKit.NSColor.whiteColor())
            field.setPlaceholderString_("Add a correction or resume as is")
            run_btn.setTitle_("Resume")
            deny_btn.setTitle_("Stop")
            status_label.setTextColor_(srgb(*accent))
            status_label.setStringValue_("Ⅱ  " + text)
            layout(busy_h)
            return
        if st == "idle":
            field.setEditable_(True)
            field.setTextColor_(AppKit.NSColor.whiteColor())
            run_btn.setTitle_("Run")
            status_label.setHidden_(True)
            layout(idle_h)
            return
        if st in ("thinking", "acting", "running"):
            # Editable while busy so Enter can preempt/update the current task.
            field.setEditable_(True)
            field.setTextColor_(AppKit.NSColor.whiteColor())
            run_btn.setTitle_("Stop")
            prefix = "● "
            status_label.setTextColor_(srgb(*accent))
            status_label.setStringValue_(prefix + (text or "Working…"))
            layout(busy_h)
            return
        if st in ("approval", "guide"):
            field.setEditable_(False)
            field.setTextColor_(srgb(1, 1, 1, 0.55))
            run_btn.setTitle_("Next" if st == "guide" else "Approve")
            deny_btn.setTitle_("Stop" if st == "guide" else "Deny")
            status_label.setTextColor_(srgb(1.0, 0.78, 0.25))
            status_label.setStringValue_(("● " if st == "guide" else "⚠ ") + text)
            layout(busy_h)
            return
        if st == "listening":
            field.setEditable_(False)
            field.setTextColor_(srgb(1, 1, 1, 0.55))
            run_btn.setTitle_("Stop")
            status_label.setTextColor_(srgb(*accent))
            status_label.setStringValue_("● " + (text or "Listening…"))
            layout(busy_h)
            return
        # terminal states
        field.setEditable_(True)
        field.setTextColor_(AppKit.NSColor.whiteColor())
        run_btn.setTitle_("Run")
        if st == "done":
            status_label.setTextColor_(srgb(*ok_color))
            status_label.setStringValue_("✓ Done: " + text)
        elif st == "error":
            status_label.setTextColor_(srgb(*err_color))
            status_label.setStringValue_("⚠ " + text)
        else:  # stopped / declined
            status_label.setTextColor_(srgb(*accent))
            status_label.setStringValue_("■ " + text)
        layout(busy_h)
        AppHelper.callLater(6.0, revert_if_current, gen)

    # -- voice ---------------------------------------------------------
    def start_recording() -> None:
        try:
            import sounddevice as sd
        except Exception as exc:
            apply_status({"state": "error", "text": f"Voice unavailable: {exc}"})
            return
        frames: list[bytes] = []
        try:
            stream = sd.InputStream(
                samplerate=16000, channels=1, dtype="int16",
                callback=lambda indata, n, t, s: frames.append(bytes(indata)),
            )
            stream.start()
        except Exception as exc:
            apply_status({"state": "error", "text": f"Microphone error: {exc}"})
            return
        rec.update(active=True, stream=stream, frames=frames)
        mic_btn.setTitle_("⏹")
        apply_status({"state": "listening", "text": "Listening… click mic to stop"})

    def stop_recording() -> None:
        if not rec["active"]:
            return
        stream = rec["stream"]
        rec.update(active=False, stream=None)
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass
        mic_btn.setTitle_("🎤")
        data = b"".join(rec["frames"])
        rec["frames"] = []
        if len(data) < 16000:  # < ~0.5s
            apply_status({"state": "error", "text": "Recording too short"})
            return
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(data)
        emit({"event": "voice", "wav_base64": base64.b64encode(buf.getvalue()).decode("ascii")})
        apply_status({"state": "thinking", "text": "Transcribing…"})
        restore_prev_app()

    # -- stdin protocol ------------------------------------------------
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
                cmd = msg.get("cmd")
                if cmd == "quit":
                    AppHelper.callAfter(do_quit)
                    return
                if cmd == "status":
                    AppHelper.callAfter(apply_status, msg)
        except Exception:
            pass
        AppHelper.callAfter(do_quit)

    def do_quit() -> None:
        try:
            panel.orderOut_(None)
        except Exception:
            pass
        AppHelper.stopEventLoop()

    # -- global hotkey -------------------------------------------------
    def start_hotkey() -> None:
        try:
            from pynput import keyboard

            def on_hotkey() -> None:
                AppHelper.callAfter(focus_input)

            listener = keyboard.GlobalHotKeys({HOTKEY: on_hotkey})
            listener.daemon = True
            listener.start()
            ui["hotkey"] = listener
        except Exception as exc:
            print(f"[bar] hotkey unavailable: {exc}", file=sys.stderr)

    layout(idle_h)
    panel.orderFrontRegardless()
    if hotkey_enabled:
        start_hotkey()
    threading.Thread(target=reader, daemon=True).start()
    AppHelper.runEventLoop()
    return 0


if __name__ == "__main__":
    if "--serve" in sys.argv:
        sys.exit(_serve())
    print("Run this through skydive.py --bar; or launch the bar server with --serve.")
