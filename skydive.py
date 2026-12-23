#!/usr/bin/env python3
"""Skydive Clone — operate your macOS desktop with OpenAI or an Anthropic-compatible API."""

from __future__ import annotations

import argparse
import base64
import re
import sys
import threading
import time
from contextlib import nullcontext

from config import (
    DEFAULT_MODEL,
    SAFETY_MODES,
    SPEED_PRESETS,
    Settings,
    anthropic_credentials_configured,
    compose_instructions,
    gemini_key_configured,
    load_custom_instructions,
    openai_key_configured,
    resolve_provider,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="skydive",
        description="Operate the desktop, a background browser or one inactive Mac app.",
    )
    parser.add_argument("task", nargs="*", help="task to perform; omit for an interactive session")
    parser.add_argument(
        "--provider",
        choices=["auto", "openai", "anthropic", "gemini"],
        help="API provider: auto (OpenAI if keyed, else Anthropic/Gemini), openai, anthropic, gemini",
    )
    parser.add_argument(
        "-m",
        "--model",
        help=(
            f"model override (OpenAI default: {DEFAULT_MODEL}; Anthropic default: "
            "claude-sonnet-4-5; Gemini default: gemini-4-hydrogen)"
        ),
    )
    parser.add_argument(
        "--vision",
        action="store_true",
        help="use the vision + function-calling loop instead of the native computer tool",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="use the legacy computer_use_preview tool (computer-use-preview model)",
    )
    parser.add_argument("--economy", action=argparse.BooleanOptionalAction, default=None,
                        help="prefer UI data, suppress duplicate Live frames and gate quiet microphone audio")
    parser.add_argument("--max-images", type=int, metavar="N",
                        help="stop before sending more than N model images per task")
    parser.add_argument("--display", help="desktop canvas: primary (default), all, or display number")
    parser.add_argument("--list-displays", action="store_true", help="list desktop displays and exit")
    parser.add_argument("--observe", choices=["hybrid", "ui", "screen"],
                        help="UI controls plus pixels (default), controls only, or pixels only")
    parser.add_argument("--live", action="store_true", help="stream the selected target to Gemini Live")
    parser.add_argument("--live-mic", action="store_true", help="also stream microphone audio during --live")
    parser.add_argument("--fps", type=float, metavar="N",
                        help="Live video frame rate target, 0.2–60 (default 1 Gemini, 60 WebRTC; env SKYDIVE_FPS)")
    parser.add_argument(
        "--webrtc",
        metavar="URL",
        help="use the WebRTC live pipeline (H.264 video, Opus audio, channel 0) with a signaling URL",
    )
    parser.add_argument("--webrtc-fps", type=float, metavar="N",
                        help="WebRTC capture/encode frame rate, 1–60 (default 60)")
    parser.add_argument("--webrtc-bitrate", type=int, metavar="BPS",
                        help="H.264 target bitrate in bits/s (500000–12000000)")
    parser.add_argument("--webrtc-token", metavar="TOKEN",
                        help="optional bearer token for WebRTC signaling (prefer SKYDIVE_WEBRTC_TOKEN)")
    parser.add_argument("--no-composite-cursor", action="store_true",
                        help="do not draw the pointer arrow into WebRTC frames")
    parser.add_argument("--capture-backend", choices=["auto", "sck", "mss"],
                        help="WebRTC frame source: auto (ScreenCaptureKit, mss fallback), sck or mss")
    parser.add_argument("--webrtc-self-test", action="store_true",
                        help="run a local WebRTC H.264/Opus/channel-0 loopback test and exit")
    parser.add_argument("--speed", choices=sorted(SPEED_PRESETS), help="action speed preset")
    parser.add_argument("--steps", type=int, help="max model steps per task (default 100)")
    parser.add_argument("--settle", type=float, help="seconds to wait after actions before screenshot")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--mode",
        choices=SAFETY_MODES,
        help=(
            "safety mode: review approves every input action (default), assist auto-allows "
            "scroll/move/navigation, auto approves routine input, guide waits for Next at each step, "
            "legacy prompts on sensitive keywords"
        ),
    )
    modes.add_argument(
        "--auto-approve", dest="mode", action="store_const", const="auto",
        help="same as --mode auto. Keep high-impact and provider safety prompts",
    )
    parser.add_argument(
        "--no-exact-labels",
        dest="prefer_exact_labels",
        action="store_false",
        default=None,
        help="disable the unique exact-label shortcut for polite requests",
    )
    parser.add_argument(
        "--no-direct",
        dest="direct",
        action="store_false",
        default=None,
        help="always send requests to the model planner",
    )
    parser.add_argument(
        "--no-confirm", action="store_true", help="do not ask approval for typed sensitive keywords"
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="skip routine and provider prompts. High-impact checkpoints remain",
    )
    parser.add_argument(
        "--no-mouse-takeover",
        action="store_true",
        help="don't yield on mouse moves/clicks (keyboard, Esc Esc and Stop still work)",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--background", action="store_true", help="run in an isolated headless browser")
    target.add_argument("--background-app", metavar="NAME", help="control one open, inactive Mac app window")
    target.add_argument("--desktop", action="store_true", help="use the real desktop even if SKYDIVE_BACKGROUND is set")
    parser.add_argument("--snapshot", metavar="PATH", help="save the final background view as a PNG after each successful task")
    parser.add_argument("--hud", action=argparse.BooleanOptionalAction, default=None,
                        help="show desktop action cues (default on) or background preview (default off)")
    parser.add_argument(
        "--bar",
        action="store_true",
        help="open the floating command bar (global hotkey, text/voice input, live status)",
    )
    parser.add_argument("--memory", action=argparse.BooleanOptionalAction, default=None,
                        help="use recent requests and saved notes in the command bar (default on)")
    parser.add_argument("--voice", action="store_true", help="speak tasks with push-to-talk microphone")
    parser.add_argument("--image-format", choices=["jpeg", "png"], help="screenshot encoding")
    parser.add_argument(
        "--type-mode",
        choices=["auto", "accessibility", "clipboard", "unicode"],
        help="desktop typing: auto (Accessibility then protected paste), accessibility, clipboard or unicode",
    )
    parser.add_argument(
        "--prompt-extensions",
        choices=["full", "compact", "off"],
        help="extended system-policy prompt block: full (default), compact or off",
    )
    parser.add_argument("--instructions", help="extra persistent instructions for the model")
    parser.add_argument("--check", action="store_true", help="check permissions and environment, then exit")
    return parser.parse_args(argv)


def apply_cli(settings: Settings, args: argparse.Namespace) -> None:
    if args.economy is not None:
        settings.economy = args.economy
    if args.display:
        settings.display = args.display.lower()
    if args.observe:
        settings.observe = args.observe
    settings.live = args.live
    settings.live_mic = args.live_mic
    if args.background_app is not None:
        settings.background_app = args.background_app.strip()
        settings.background = True
    elif args.desktop or args.background:
        settings.background = args.background
        settings.background_app = ""
    if settings.background:
        settings.mouse_takeover = False
    if args.provider:
        settings.provider = args.provider
    if settings.live:
        settings.provider = "gemini"
        settings.gemini_model = "gemini-live-1"
        settings.direct = False
    if args.model:
        settings.model = args.model
        if args.vision or settings.observe == "ui" or (settings.economy and settings.observe == "hybrid"):
            settings.vision_model = args.model
        resolved = resolve_provider(settings)
        if resolved == "anthropic":
            settings.anthropic_model = args.model
        elif resolved == "gemini":
            settings.gemini_model = args.model
    if args.vision:
        settings.tool = "vision"
    elif args.preview:
        settings.tool = "preview"
    if args.speed:
        settings.speed = args.speed
    if args.steps is not None:
        settings.max_steps = max(1, args.steps)
    if args.settle is not None:
        settings.settle_seconds = max(0.0, args.settle)
    if args.fps is not None:
        settings.live_fps = min(60.0, max(0.2, float(args.fps)))
        settings.webrtc_fps = min(60.0, max(1.0, float(args.fps)))
    if args.webrtc:
        settings.webrtc_url = args.webrtc.strip()
        settings.direct = False
    if args.webrtc_fps is not None:
        settings.webrtc_fps = min(60.0, max(1.0, float(args.webrtc_fps)))
    if args.webrtc_bitrate is not None:
        settings.webrtc_bitrate = min(12_000_000, max(500_000, int(args.webrtc_bitrate)))
    if args.webrtc_token:
        settings.webrtc_token = args.webrtc_token.strip()
    if args.no_composite_cursor:
        settings.composite_cursor = False
    if args.capture_backend:
        settings.capture_backend = args.capture_backend
    if args.mode:
        settings.mode = args.mode
    if args.prefer_exact_labels is not None:
        settings.prefer_exact_labels = args.prefer_exact_labels
    if args.direct is not None:
        settings.direct = args.direct
    if args.no_confirm:
        settings.confirm_sensitive = False
    if args.yes:
        settings.auto_approve = True
    if args.no_mouse_takeover:
        settings.mouse_takeover = False
    if args.hud is not None:
        settings.hud = args.hud
    if args.bar:
        settings.bar = True
    if args.memory is not None:
        settings.memory = args.memory
    if args.voice:
        settings.voice = True
    if args.image_format:
        settings.image_format = args.image_format
    if args.type_mode:
        settings.type_mode = args.type_mode
    if args.prompt_extensions:
        settings.prompt_extensions = args.prompt_extensions
    if args.instructions:
        extra = args.instructions.strip()
        settings.env_instructions = (
            f"{settings.env_instructions}\n{extra}".strip()
            if settings.env_instructions
            else extra
        )
        settings.instructions = compose_instructions(
            settings.env_instructions, load_custom_instructions()
        )


def resolve_mode(settings: Settings) -> str:
    """Pick the API loop: computer | preview | vision."""
    if settings.observe == "ui" or (settings.economy and settings.observe == "hybrid"):
        return "vision"
    if settings.tool in ("computer", "preview", "vision"):
        return settings.tool
    name = settings.model.lower()
    if "computer-use" in name:
        return "preview"
    if name.startswith(("gpt-4", "gpt-3", "o1", "o3", "o4")):
        return "vision"
    return "computer"


def _check_harness(settings) -> int:
    """Verify Accessibility, screen capture and microphone; shared by all providers."""
    ok = True

    # Accessibility (required to post mouse/keyboard events).
    trusted = False
    try:
        import ctypes

        appserv = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        appserv.AXIsProcessTrusted.restype = ctypes.c_bool
        trusted = bool(appserv.AXIsProcessTrusted())
    except Exception:
        trusted = False
    print(f"  Accessibility (input control): {'granted' if trusted else 'NOT granted'}")
    if not trusted:
        ok = False

    # Screen Recording (required to capture the screen).
    try:
        from screen import ScreenCapture

        from contextlib import closing

        with closing(ScreenCapture(display=settings.display)) as capture:
            print("  " + capture.layout.describe())
            if settings.observe == "ui":
                print("  UI-only mode. Screen capture disabled.")
            elif capture.grab().convert("L").getextrema()[1] == 0:
                print("  Screen capture: all black. Check Screen Recording permission.")
                ok = False
            else:
                print("  Screen capture: ok")
    except Exception as exc:
        print(f"  Screen capture: FAILED ({exc})")
        ok = False

    # Microphone (optional, for --voice).
    try:
        import sounddevice as sd

        default_in = sd.default.device[0]
        found = default_in is not None and default_in != -1
        print(f"  Microphone: {'found' if found else 'none detected (optional, needed for --voice)'}")
    except Exception as exc:
        print(f"  Microphone: unavailable ({exc}) (optional)")
    return 0 if ok else 1


def _background_target(settings, abort):
    if settings.background_app:
        from background_mac import BackgroundWindow

        return BackgroundWindow(abort, settings.background_app, settings.image_format, ui_only=settings.observe == "ui")
    from background import BackgroundBrowser

    return BackgroundBrowser(abort, settings.image_format)


def _background_error(exc):
    print(f"Background target unavailable: {exc}", file=sys.stderr)
    if isinstance(exc, ImportError) or "Executable doesn't exist" in str(exc):
        print("Install with .venv/bin/pip install -r requirements.txt and "
              ".venv/bin/python -m playwright install chromium --only-shell", file=sys.stderr)


def run_check(settings: Settings) -> int:
    ok = True
    provider = resolve_provider(settings)
    print("Skydive environment check")
    print(f"  provider: {provider}")
    if provider == "anthropic":
        has = anthropic_credentials_configured(settings)
        which = (
            "ANTHROPIC_AUTH_TOKEN"
            if (settings.anthropic_auth_token or "").strip()
            else "ANTHROPIC_API_KEY"
        )
        print(
            f"  credentials: {'set (' + which + ')' if has else 'MISSING (set ANTHROPIC_AUTH_TOKEN or ANTHROPIC_API_KEY)'}"
        )
        print(f"  base URL: {settings.anthropic_base_url or 'https://api.anthropic.com (default)'}")
        print(f"  model: {settings.anthropic_model}")
        if not has:
            ok = False
        if settings.voice and not openai_key_configured(settings):
            print("  --voice: needs OPENAI_API_KEY for transcription (missing)")
            ok = False
    elif provider == "gemini":
        has = gemini_key_configured(settings)
        print(
            f"  GEMINI_API_KEY: {'set' if has else 'MISSING (set GEMINI_API_KEY in .env or export it)'}"
        )
        print(f"  model: {settings.gemini_model}")
        if not has:
            ok = False
        if settings.voice and not openai_key_configured(settings):
            print("  --voice: needs OPENAI_API_KEY for transcription (missing)")
            ok = False
    else:
        has = openai_key_configured(settings)
        print(
            f"  OPENAI_API_KEY: {'set' if has else 'MISSING or template placeholder (put a real key in .env or export it)'}"
        )
        print(f"  model: {settings.model}  |  vision model: {settings.vision_model}")
        if not has:
            ok = False

    if settings.background:
        from contextlib import closing
        from safety import AbortController

        try:
            with closing(_background_target(settings, AbortController(False))) as target:
                from safety import SafetyGate
                from ui_state import Observer

                observer = Observer(target, settings.observe, SafetyGate(), target.abort)
                shot = observer.screenshot()
                print(f"  Background: {settings.background_app or 'Chromium'} "
                      f"{shot.width}x{shot.height} • {settings.observe} OK")
        except Exception as exc:
            _background_error(exc)
            return 1
        return 0 if ok else 1

    harness_rc = _check_harness(settings)
    if harness_rc != 0:
        ok = False

    if settings.observe == "ui":
        return 0 if ok else 1
    print(
        "\nPermissions are per-app: grant Screen Recording and Accessibility to the terminal/app "
        "running this script in System Settings > Privacy & Security, then restart that app."
    )
    return 0 if ok else 1


_WALKTHROUGH = re.compile(
    r"^(?:(?:could|can|would|will) you\s+)?(?:please\s+)?"
    r"(?:(?:guide me through|walk me through|show me how to)\b[,:]?|guide:)\s*",
    re.IGNORECASE,
)


def handle_mode_command(task, settings, safety, bar):
    """Consume a typed session command locally. Never route mode changes through the planner."""
    words = task.lower().split()
    if not words or words[0] != "/mode":
        return False
    if len(words) != 2 or words[1] not in ("auto", "review"):
        message = "Use /mode auto or /mode review."
        status = "error"
    elif settings.mode == "guide":
        message = "This is a walkthrough-only session. Restart without --mode guide to automate."
        status = "error"
    else:
        settings.mode = safety.mode = words[1]
        # A session switch also revokes any broader --yes override.
        settings.auto_approve = safety.auto_approve = False
        bar.auto_approve = settings.mode == "auto"
        message = ("Auto-approve on. High-impact actions still ask."
                   if bar.auto_approve else "Review on. Each input action needs approval.")
        status = "done"
    print(message)
    if bar.enabled:
        bar.status(status, message)
    return True


def wait_for_step(bar, abort, text):
    """Keep the marked target visible until the user finishes the step or stops."""
    print(f"  {text}   •   Do this step, then click Next.")
    bar.status("guide", text)
    while True:
        abort.check()
        event = bar.next_event_timeout(0.2)
        if event is None:
            continue
        kind = event.get("event")
        if kind == "next":
            abort.wait(0.12)  # Let the app regain focus before resolving another target.
            abort.check()
            return
        if kind in ("stop", "quit", "eof"):
            abort.abort("Walkthrough stopped")
            abort.check()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = Settings.from_env()
    apply_cli(settings, args)
    meter = None
    instructions = None

    if args.webrtc_self_test:
        cap_base = None
        cap_sck = None
        try:
            from webrtc_transport import self_test

            fps = args.webrtc_fps or args.fps or 30.0
            if args.capture_backend == "sck":
                from screen import ScreenCapture
                from screen_capture_kit import open_screen_capture_kit

                cap_base = ScreenCapture()
                cap_sck = open_screen_capture_kit(cap_base, fps=fps)
                result = self_test(
                    fps=fps, seconds=1.2, capture=cap_sck, composite_cursor=True
                )
            else:
                result = self_test(fps=fps, seconds=1.2)
            print(
                "WebRTC self-test OK • H.264 video • Opus audio • channel 0 • "
                f"{result['frames_received']} frames received "
                f"({result['first_frame'][0]}x{result['first_frame'][1]} "
                f"{result['first_frame'][2]}) • {result['audio_frames_received']} audio frames • "
                f"{result['packets_sent']} RTP video packets sent"
            )
            print("SDP:", "; ".join(result["h264_sdp"][:1] + result["opus_sdp"][:1]))
            return 0
        except Exception as exc:
            print(f"WebRTC self-test FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        finally:
            if cap_sck is not None:
                cap_sck.close()
            if cap_base is not None:
                cap_base.close()
    if args.list_displays:
        from displays import Layout
        print(Layout("all").describe())
        return 0
    if args.max_images is not None and args.max_images < 0:
        print("--max-images must be nonnegative.", file=sys.stderr)
        return 2
    if settings.economy and settings.observe == "hybrid" and args.preview:
        print("--preview requires images. Use --observe screen or drop --preview.", file=sys.stderr)
        return 2
    if settings.observe not in ("hybrid", "screen", "ui"):
        print("Invalid SKYDIVE_OBSERVE. Choose hybrid, screen or ui.", file=sys.stderr)
        return 2
    webrtc_mode = bool(settings.webrtc_url)
    if args.live and webrtc_mode:
        print("Choose either --live (Gemini Live) or --webrtc URL, not both.", file=sys.stderr)
        return 2
    if webrtc_mode:
        settings.direct = False
        if settings.background:
            print("--webrtc streams the Mac desktop and does not support --background or --background-app.", file=sys.stderr)
            return 2
        if settings.observe == "ui":
            print("--webrtc streams H.264 screen video. Choose hybrid or screen observation.", file=sys.stderr)
            return 2
        if settings.mode == "guide":
            print("--webrtc live mode does not support --mode guide.", file=sys.stderr)
            return 2
        if args.preview or args.vision:
            print("--webrtc uses its own H.264 media stream; drop --vision/--preview.", file=sys.stderr)
            return 2
    if settings.background and args.display:
        print("--display applies only to desktop control.", file=sys.stderr)
        return 2
    if settings.live and settings.observe == "ui":
        print("--live streams images. Choose hybrid or screen, or omit --live for UI-only tasks.", file=sys.stderr)
        return 2
    if settings.observe == "ui" and (args.snapshot or args.preview or (settings.show_hud and settings.background)):
        print("UI-only mode excludes screenshots, background previews and --preview.", file=sys.stderr)
        return 2
    if settings.live_mic and not (settings.live or webrtc_mode):
        print("--live-mic requires --live or --webrtc.", file=sys.stderr)
        return 2
    if settings.live and (args.provider not in (None, "auto", "gemini") or args.preview or args.vision
                          or settings.mode == "guide"):
        print("--live uses Gemini Live and does not support --vision, --preview or guide mode.", file=sys.stderr)
        return 2
    if args.background_app is not None and not settings.background_app:
        print("--background-app needs an exact app name.", file=sys.stderr)
        return 2
    if settings.background and settings.mode == "guide":
        print("Guide annotations require --desktop. Use --hud for a background preview.", file=sys.stderr)
        return 2
    if args.snapshot and (not settings.background or not args.snapshot.lower().endswith(".png")):
        print("--snapshot requires a background target and a .png path.", file=sys.stderr)
        return 2
    if args.check:
        return run_check(settings)

    from instructions_store import InstructionsStore
    from usage import UsageMeter

    instructions = InstructionsStore()
    if settings.usage_meter:
        meter = UsageMeter(weekly_token_budget=settings.weekly_token_budget)
    if webrtc_mode:
        provider = "webrtc"
        missing_credentials = ""
    else:
        provider = resolve_provider(settings)
        missing_credentials = ""

    if provider == "webrtc":
        pass
    elif provider == "anthropic":
        if args.vision or args.preview:
            print("--vision/--preview only apply to the OpenAI provider.", file=sys.stderr)
            return 2
        if settings.voice and anthropic_credentials_configured(settings) and not openai_key_configured(settings):
            print(
                "--voice transcription uses OpenAI (gpt-4o-transcribe); set OPENAI_API_KEY too, or drop --voice.",
                file=sys.stderr,
            )
            return 2
        if not anthropic_credentials_configured(settings):
            missing_credentials = (
                "Missing Anthropic credentials. Set ANTHROPIC_AUTH_TOKEN (or ANTHROPIC_API_KEY) "
                "and optionally ANTHROPIC_BASE_URL / SKYDIVE_ANTHROPIC_MODEL in .env or your environment."
            )
    elif provider == "gemini":
        if args.vision or args.preview:
            print("--vision/--preview only apply to the OpenAI provider.", file=sys.stderr)
            return 2
        if settings.voice and gemini_key_configured(settings) and not openai_key_configured(settings):
            print(
                "--voice transcription uses OpenAI (gpt-4o-transcribe); set OPENAI_API_KEY too, or drop --voice.",
                file=sys.stderr,
            )
            return 2
        if not gemini_key_configured(settings):
            missing_credentials = (
                "Missing GEMINI_API_KEY. Set GEMINI_API_KEY in .env or export it, "
                "then use --provider gemini (optional --model / SKYDIVE_GEMINI_MODEL)."
            )
    else:
        if not openai_key_configured(settings):
            missing_credentials = (
                "Missing OPENAI_API_KEY (template placeholder ignored). Copy .env.example to .env "
                "and add a real key, or export OPENAI_API_KEY=sk-..., or use --provider anthropic."
            )

    from agent import AgentError, ComputerAgent, VisionAgent
    from bar import HOTKEY_LABEL, CommandBar, bar_ignore_rect
    from bar_memory import BarMemory, note_path
    from direct import DirectError, try_direct
    from executor import Executor
    from input_mac import MacInput
    from mac_apps import foreground_identity
    from overlay import Overlay
    from safety import (
        AbortController,
        AbortedError,
        DeclinedError,
        SafetyBlockedError,
        SafetyGate,
        TaskInterrupted,
    )
    from screen import ScreenCapture

    client = None
    stt_client = None
    if provider == "webrtc":
        mode = "webrtc"
        model_name = "webrtc-h264"
    elif provider == "anthropic":
        mode = "anthropic"
        model_name = settings.anthropic_model
        if anthropic_credentials_configured(settings):
            from anthropic import Anthropic

            from anthropic_agent import AnthropicAgent

            kwargs: dict = {
                "max_retries": 0,  # Application retries are individually metered.
                # Identify as our own client (opencode Go asks clients not to use a generic SDK UA).
                "default_headers": {"User-Agent": "skydive-clone/1.0"},
            }
            if (settings.anthropic_auth_token or "").strip():
                kwargs["auth_token"] = settings.anthropic_auth_token.strip()
            elif (settings.anthropic_api_key or "").strip():
                kwargs["api_key"] = settings.anthropic_api_key.strip()
            if (settings.anthropic_base_url or "").strip():
                kwargs["base_url"] = settings.anthropic_base_url.strip()
            client = Anthropic(**kwargs)
            if settings.voice:
                from openai import OpenAI

                stt_client = OpenAI(api_key=settings.api_key or None)
    elif provider == "gemini":
        mode = "live" if settings.live else "gemini"
        model_name = settings.gemini_model
        if gemini_key_configured(settings) and settings.voice:
            from openai import OpenAI

            stt_client = OpenAI(api_key=settings.api_key or None)
    else:
        mode = resolve_mode(settings)
        model_name = settings.vision_model if mode == "vision" else settings.model
        if openai_key_configured(settings):
            from openai import OpenAI

            client = OpenAI(api_key=settings.api_key or None, max_retries=0)
            stt_client = client

    abort = AbortController(mouse_takeover=settings.mouse_takeover)
    abort.keyboard_takeover = not settings.background
    target_label = ""
    preview = None
    import Quartz

    listen_esc = Quartz.CGPreflightListenEventAccess()
    if settings.background:
        target_label = settings.background_app or "Chromium"
        try:
            capture = inp = _background_target(settings, abort)
        except Exception as exc:
            _background_error(exc)
            return 1
        overlay = None
        if settings.show_hud:
            preview = Overlay()
            capture.preview = preview.preview
        print(f"Background • {target_label} • independent pointer and keyboard")
    else:
        try:
            capture = ScreenCapture(image_format=settings.image_format, display=settings.display)
        except Exception as exc:
            print(f"Failed to initialize screen capture: {exc}", file=sys.stderr)
            return 1
        if settings.bar:
            abort.ignore_rect = bar_ignore_rect(capture.layout.available[0].width)
        overlay = Overlay(enabled=settings.show_hud, bounds=capture.layout.bounds,
                          displays=capture.layout.displays)
        print(capture.layout.describe())
        preset = settings.preset
        inp = MacInput(
            move_duration=preset["move"],
            type_delay=preset["type_delay"],
            click_hold=preset["click_hold"],
            type_mode=settings.type_mode,
            abort_check=abort.check,
        )

    if listen_esc:
        abort.start()
    safety = SafetyGate(
        confirm_sensitive=settings.confirm_sensitive,
        auto_approve=settings.auto_approve,
        mode=settings.mode,
        controller=abort,
        app_guard=None if settings.background else foreground_identity,
    )
    from ui_state import Observer

    capture = Observer(capture, settings.observe, safety, abort)
    print(f"Observation: {settings.observe}" + (" • economy" if settings.economy else "") + (" • Gemini Live" if settings.live else "")
          + (" • WebRTC H.264/Opus" if webrtc_mode else "")
          + (" • microphone streaming enabled" if settings.live_mic else ""))
    bar = CommandBar(enabled=settings.bar, target=target_label)
    memory = BarMemory(note_path(settings), settings.memory) if bar.enabled else None
    if memory:
        bar.memory_status = memory.indicator
        if memory.enabled:
            print("Bar memory on. Recent requests, results and saved notes may accompany model calls. "
                  "Type /memory off to disable.")
    bar.auto_approve = settings.mode != "guide" and (settings.mode == "auto" or settings.auto_approve)
    if bar.auto_approve:
        print("Auto-approve ON. Detected high-impact actions still require confirmation.")
        if settings.auto_approve:
            print("--yes also accepts provider safety checks.")

    from runtime import AgentRuntime, PerceptionWorker
    from task_queue import classify_interruption

    runtime = AgentRuntime(settings)
    perception_worker = None
    if not settings.background and settings.observe != "ui":
        import screen as _screen_module

        desktop_capture_cls = getattr(_screen_module, "ScreenCapture", None)
        if (
            isinstance(desktop_capture_cls, type)
            and isinstance(getattr(capture, "source", None), desktop_capture_cls)
        ):
            def perception_snapshot():
                worker_capture = desktop_capture_cls(
                    image_format=settings.image_format, display=settings.display
                )
                try:
                    return worker_capture.grab("points")
                finally:
                    worker_capture.close()

            perception_worker = PerceptionWorker(
                perception_snapshot,
                interval=max(0.5, settings.effective_settle),
                on_fingerprint=runtime.perception_update,
            )
            perception_worker.start()

    def interrupt_listener(msg: dict) -> bool:
        """Consume new user input while a task runs; the GUI loop checks between actions."""
        etype = msg.get("event")
        if etype == "interrupt":
            text = str(msg.get("text", "")).strip()
            if text:
                runtime.request_interrupt(text)
            return True
        if etype == "submit":
            text = str(msg.get("text", "")).strip()
            if text and not text.startswith("/") and text not in ("quit", "exit"):
                runtime.request_interrupt(text)
                return True
            return False
        if etype == "voice":
            payload = msg

            def transcribe_interrupt() -> None:
                if stt_client is None:
                    print("[interrupt] voice needs OPENAI_API_KEY for transcription")
                    return
                try:
                    from voice import transcribe

                    wav = base64.b64decode(payload.get("wav_base64", ""))
                    text = transcribe(stt_client, wav, settings.transcribe_model).strip()
                    if text:
                        runtime.request_interrupt(text)
                except Exception as exc:
                    print(f"[interrupt] voice transcription failed: {exc}")

            threading.Thread(target=transcribe_interrupt, daemon=True).start()
            return True
        return False

    def approve_via_bar(detail: str) -> bool:
        if not bar.enabled:
            return False
        review_id = bar.status("approval", "Checking this action for safety — " + detail)
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            event = bar.next_event_timeout(0.25)
            if event is None:
                abort.check()  # Esc Esc / Ctrl+C can cancel while waiting
                continue
            etype = event.get("event")
            if etype == "approval" and event.get("review_id", review_id) == review_id:
                abort.wait(0.12)
                abort.check()
                return bool(event.get("approved"))
            if etype in ("stop", "quit", "eof"):
                abort.abort("Stopped during approval")
                abort.check()
        return False

    if settings.bar:
        bar.set_abort(abort)
        if bar.enabled:
            safety.approver = approve_via_bar

    def on_status(kind: str, text: str) -> None:
        if bar.enabled and kind in ("thinking", "acting", "running"):
            bar.status(kind, text)

    if mode == "computer":
        coord_scale = (capture.scale_x, capture.scale_y)
    else:
        coord_scale = (1.0, 1.0)
    executor = Executor(
        inp,
        safety,
        overlay=overlay,
        point_width=capture.point_width,
        point_height=capture.point_height,
        coord_scale=coord_scale,
        layout=getattr(capture, "layout", None),
        request_image=capture.request_image,
        control_at=capture.control_at,
        observer=capture,
        abort_check=abort.check,
        yield_to_user=abort.yield_to_user,
    )

    model_ready = mode == "webrtc" or client is not None or (
        provider == "gemini" and gemini_key_configured(settings)
    )
    live_prewarm = None
    runner = None
    if model_ready:
        if mode == "webrtc":
            from webrtc_agent import WebRTCAgent

            runner = WebRTCAgent(
                settings,
                capture,
                executor,
                safety,
                abort,
                overlay,
                on_status=on_status,
            )
        elif mode == "live":
            from live_agent import LiveAgent, LivePrewarm

            live_prewarm = LivePrewarm(settings, capture)
            live_prewarm.start()
            runner = LiveAgent(
                settings, capture, executor, abort, overlay, on_status, prewarm=live_prewarm
            )
        elif mode == "gemini":
            from gemini_agent import GeminiAgent

            runner = GeminiAgent(
                None, settings, capture, executor, safety, abort, overlay, on_status=on_status
            )
        elif mode == "anthropic":
            runner = AnthropicAgent(
                client, settings, capture, executor, safety, abort, overlay, on_status=on_status
            )
        elif mode == "vision":
            runner = VisionAgent(
                client, settings, capture, executor, safety, abort, overlay, on_status=on_status
            )
        else:
            runner = ComputerAgent(
                client,
                settings,
                capture,
                executor,
                safety,
                abort,
                overlay,
                mode=mode,
                on_status=on_status,
            )

    if runner is not None:
        tool_label = (
            "anthropic-messages"
            if mode == "anthropic"
            else (
                "gemini-generate-content"
                if mode == "gemini"
                else ("webrtc-h264-opus-channel0" if mode == "webrtc" else mode)
            )
        )
        print(
            f"Skydive • provider={provider} • model={model_name} • tool={tool_label} • "
            f"mode={settings.mode} • speed={settings.speed} • "
            f"screen={capture.point_width}x{capture.point_height}"
        )
    else:
        print(
            f"Skydive • mode={settings.mode} • direct commands only "
            f"(no model credentials) • screen={capture.point_width}x{capture.point_height}"
        )
    controls = ["Ctrl+C"]
    if listen_esc:
        controls.append("Esc Esc")
    if not listen_esc:
        print("Global input monitoring unavailable. Use Stop in the bar or Ctrl+C in the terminal.")
    if listen_esc and not settings.background and settings.mode != "guide":
        print("Desktop takeover enabled for keyboard" +
              (" and mouse." if settings.mouse_takeover else "."))
    if bar.enabled:
        controls.append("Stop")
    print(f"Controls: {' or '.join(controls)} to stop • safety mode={settings.mode}")

    exit_code = 0

    def on_direct_step(desc: str) -> None:
        print(f"  [direct] {desc}")
        if bar.enabled:
            bar.status("acting", desc)
        if preview:
            capture.grab()

    def run_task(task: str, preserve_runtime: bool = False, count_prompt: bool = True) -> None:
        from usage import measure

        if meter is not None and count_prompt:
            meter.begin_prompt(settings.speed)
        # Resume starts a fresh planner turn, but it shares the original image budget.
        try:
            with measure(args.max_images) as stats:
                try:
                    resuming = False
                    while True:
                        update = run_once(
                            task, resuming, stats, preserve_runtime=preserve_runtime
                        )
                        preserve_runtime = False
                        if update is None:
                            return
                        if not resuming:
                            task += ("\n\nResume from the current screen. Check what already happened. "
                                     "Do not repeat completed actions. If uncertain about a prior side effect, stop and ask.")
                            resuming = True
                        if update:
                            task += "\nUser correction: " + update
                finally:
                    if meter is not None:
                        meter.add(stats)
                        print(meter.summary())
        except TaskInterrupted as exc:
            new_message = str(exc.message or "").strip()
            runtime.clear_interrupts()
            decision = classify_interruption(new_message)
            if decision == "cancel" or not new_message:
                runtime.cancel_task(new_message or "cancelled")
                print(f"\n⏹  Cancelled by new request: {new_message}")
                if bar.enabled:
                    bar.status("stopped", "Cancelled by new request")
                return
            # Pause cleanly after the current atomic action and save the old queue.
            snapshot = runtime.suspend()
            print(f"\n⏸  Interrupted by new request: {new_message}")
            if bar.enabled:
                bar.status("thinking", f"Interrupt: {new_message[:80]}")
            # Run the new high-priority request; nested interruptions recurse.
            run_task(new_message)
            if runtime.has_suspended() and not runtime.cancel_requested:
                restored = runtime.resume_suspended()
                queue_rows = restored.get("queue") or []
                pending = [
                    f"{row.get('title')} [{row.get('status')}]"
                    for row in queue_rows
                    if row.get("status") not in ("done", "cancelled")
                ]
                resume_task = (
                    f"Resume the interrupted task: {restored.get('task', task)}. "
                    "Check the current screen and continue from where it stopped. "
                    "Do not repeat actions already completed. Remaining milestones: "
                    + ("; ".join(pending) if pending else "finish the task and verify")
                )
                run_task(resume_task, preserve_runtime=True, count_prompt=False)

    def run_once(task: str, resuming: bool, stats, preserve_runtime: bool = False):
        nonlocal exit_code
        abort.reset(grace=0.15 if bar.enabled else 0)
        executor.begin_task()
        previous_label = memory.last_label if memory else None
        if memory:
            # A stopped or failed request breaks the chain of local label references.
            memory.last_label = None
        capture.begin_task(task, economy=settings.economy, live=settings.live)
        started = time.monotonic()
        print(f"\n▶ Task: {task}")
        if bar.enabled:
            bar.status("thinking", "Starting…")
        keep_overlay = False
        original_mode, original_takeover = settings.mode, abort.mouse_takeover
        original_keyboard = abort.keyboard_takeover
        step_bar = bar
        runtime_scope = runtime.active()
        runtime_scope.__enter__()
        abort.interrupt_check = runtime.check_interrupt
        previous_listener = bar.listener if bar.enabled else None
        if bar.enabled:
            bar.listener = interrupt_listener
        if not preserve_runtime:
            if not resuming:
                runtime.begin_task(task)
            else:
                runtime.task = task
        else:
            runtime.task = task
        try:
            if overlay:
                overlay.hide()
                overlay.clear()
            prefix = _WALKTHROUGH.match(task)
            direct_task = task[prefix.end():].strip() if prefix else task
            if prefix or settings.mode == "guide":
                if settings.background or settings.live:
                    raise DirectError("Walkthroughs require desktop mode with Live off.")
                if not direct_task:
                    raise DirectError("Name a task or a sequence of steps to walk through.")
                settings.mode = safety.mode = "guide"
                abort.mouse_takeover = False
                abort.keyboard_takeover = False
                if not bar.enabled:
                    step_bar = CommandBar()
                    if not step_bar.enabled:
                        raise DirectError("Could not open walkthrough controls.")
                    step_bar.set_abort(abort)
                    step_bar.status("thinking", "Preparing walkthrough…")
                executor.guide_step = lambda text: wait_for_step(step_bar, abort, text)
            outcome = None
            if settings.direct and not resuming:
                outcome = try_direct(
                    direct_task,
                    capture=capture,
                    executor=executor,
                    overlay=overlay,
                    abort=abort,
                    prefer_exact_labels=settings.prefer_exact_labels,
                    has_instructions=bool(settings.instructions),
                    on_step=on_direct_step,
                    previous_label=previous_label,
                    bar_session=bool(memory),
                    has_context=bool(memory and memory.recent),
                )
            if outcome is not None:
                result = outcome.text
                keep_overlay = outcome.has_markers
                if overlay and overlay.visible:
                    if keep_overlay and args.task and not bar.enabled:
                        abort.wait(4.0)
                    elif not keep_overlay and executor.step:
                        abort.wait(0.65)
            else:
                if runner is None:
                    raise AgentError(missing_credentials or "No API credentials configured.")
                abort.can_pause = bar.can_pause = bar.enabled and settings.mode != "guide"
                with memory.for_task() if memory else nullcontext():
                    try:
                        result = runner.run(direct_task)
                        abort.check()
                    finally:
                        print(stats.summary())
            if args.snapshot:
                capture.save(args.snapshot)
                print(f"  Saved background view to {args.snapshot}")
            if memory and not abort.aborted:
                memory.record(task, result, direct=outcome, guide=settings.mode == "guide")
                bar.memory_status = memory.indicator
            if not abort.aborted and not str(result).startswith("(stopped after"):
                runtime.complete_task(str(result))
                runtime.wait_workers(timeout=0.4)
            elapsed = time.monotonic() - started
            print(f"\n✅ Done in {elapsed:.1f}s: {result}")
            if bar.enabled:
                bar.status("done", result)
        except TaskInterrupted:
            raise
        except AbortedError as exc:
            if abort.paused and bar.enabled:
                if overlay:
                    overlay.hide()
                bar.can_pause = False
                bar.status("paused", f"Paused ({exc}). Resume checks the current screen.")
                while abort.paused:
                    event = bar.next_event_timeout(0.15)
                    if event is None:
                        continue
                    if event.get("event") == "resume":
                        time.sleep(0.12)
                        if abort.paused:
                            return str(event.get("text") or "").strip()
                    if event.get("event") in ("stop", "quit", "eof"):
                        abort.abort("Stopped while paused")
            elapsed = time.monotonic() - started
            print(f"\n⏹  Stopped ({exc}) after {elapsed:.1f}s. Control is back with you.")
            if bar.enabled:
                bar.status("stopped", f"Stopped ({exc}) — control is back with you")
        except SafetyBlockedError as exc:
            exit_code = 1
            print(f"\n⏸  {exc}")
            if bar.enabled:
                bar.status("stopped", str(exc))
        except DeclinedError as exc:
            print(f"\n⏹  Declined: {exc}")
            if bar.enabled:
                bar.status("stopped", f"Declined: {exc}")
        except DirectError as exc:
            print(f"\n❌ {exc}")
            if bar.enabled:
                bar.status("error", str(exc))
            exit_code = 1
        except AgentError as exc:
            print(f"\n❌ {exc}")
            if bar.enabled:
                bar.status("error", str(exc))
            exit_code = 1
        except KeyboardInterrupt:
            print("\n⏹  Interrupted.")
            if bar.enabled:
                bar.status("stopped", "Interrupted")
        except Exception as exc:
            print(f"\n❌ Unexpected error: {type(exc).__name__}: {exc}")
            if bar.enabled:
                bar.status("error", f"{type(exc).__name__}: {exc}")
            exit_code = 1
        finally:
            abort.interrupt_check = None
            if bar.enabled:
                bar.listener = previous_listener
            runtime_scope.__exit__(None, None, None)
            settings.mode = safety.mode = original_mode
            abort.mouse_takeover = original_takeover
            abort.keyboard_takeover = original_keyboard
            abort.can_pause = bar.can_pause = False
            executor.guide_step = None
            capture.frame = None
            capture.observed_origin = None
            if step_bar is not bar:
                step_bar.close()
            if overlay and not keep_overlay:
                overlay.hide()
                overlay.clear()
            if live_prewarm is not None:
                live_prewarm.start()

    def handle_bar_voice(event: dict) -> None:
        import base64

        from voice import transcribe

        if stt_client is None:
            bar.status("error", "Voice needs OPENAI_API_KEY for transcription")
            return
        try:
            wav = base64.b64decode(event.get("wav_base64", ""))
        except Exception:
            bar.status("error", "Bad audio payload")
            return
        bar.status("thinking", "Transcribing…")
        try:
            task = transcribe(stt_client, wav, settings.transcribe_model)
        except Exception as exc:
            bar.status("error", f"Transcription failed: {exc}")
            return
        if task:
            print(f"🗣  {task}")
            run_task(task)
        else:
            bar.status("error", "No speech recognized")

    try:
        if bar.enabled:
            focus = f"press {HOTKEY_LABEL} or click" if listen_esc else "click"
            print(f"\nCommand bar active: {focus} to focus. Type /quit to exit or click Stop to cancel.")
            bar.status("idle")
            try:
                while True:
                    event = bar.next_event()
                    etype = event.get("event")
                    if etype in ("quit", "eof"):
                        break
                    if etype in ("submit", "interrupt"):
                        task = str(event.get("text", "")).strip()
                        if task in ("/quit", "/exit", "quit", "exit"):
                            break
                        if instructions is not None and task.lower().startswith("/instructions"):
                            reply = instructions.command(task)
                            instructions.rebuild(settings)
                            bar.status("done", reply)
                            print(reply)
                            continue
                        if meter is not None and task.strip().lower() == "/usage":
                            reply = meter.summary()
                            bar.status("done", reply)
                            print(reply)
                            continue
                        reply = memory.command(task) if memory else None
                        if reply is not None:
                            settings.memory = memory.enabled
                            runtime.enabled = settings.memory
                            bar.memory_status = memory.indicator
                            bar.status("done", reply)
                            print(reply)
                            continue
                        if task and not handle_mode_command(task, settings, safety, bar):
                            run_task(task)
                    elif etype == "voice":
                        handle_bar_voice(event)
            except KeyboardInterrupt:
                print("\nExiting.")
        elif args.task:
            task = " ".join(args.task).strip()
            if task:
                run_task(task)
        else:
            print("\nType a task to run, or /quit to exit.")
            while True:
                try:
                    if settings.voice:
                        from voice import record_push_to_talk, transcribe

                        wav = record_push_to_talk()
                        if not wav:
                            continue
                        print("   transcribing...")
                        try:
                            task = transcribe(stt_client, wav, settings.transcribe_model)
                        except Exception as exc:
                            print(f"[voice] transcription failed: {exc}")
                            continue
                        print(f"🗣  {task}")
                    else:
                        prompt = "skydive [AUTO]> " if bar.auto_approve else "skydive> "
                        task = input("\n" + prompt).strip()
                        if handle_mode_command(task, settings, safety, bar):
                            continue
                        if instructions is not None and task.lower().startswith("/instructions"):
                            reply = instructions.command(task)
                            instructions.rebuild(settings)
                            print(reply)
                            continue
                        if meter is not None and task.strip().lower() == "/usage":
                            print(meter.summary())
                            continue
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if not task:
                    continue
                if task in ("/quit", "/exit", "quit", "exit"):
                    break
                run_task(task)
    finally:
        if runner is not None and hasattr(runner, "close"):
            try:
                runner.close()
            except Exception:
                pass
        if live_prewarm is not None:
            live_prewarm.stop()
        abort.stop()
        if perception_worker is not None:
            perception_worker.stop()
        if preview:
            preview.close()
        capture.close()
        if overlay:
            overlay.close()
        if bar:
            bar.close()
        runtime.close()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
