# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
VERSION = __import__("os").environ.get("SKYDIVE_VERSION", "0.1.0")
ICON = str(Path(SPECPATH) / "Skydive.icns")
if not Path(ICON).is_file():
    ICON = None

LOCAL_MODULES = [
    "action_guard", "agent", "anthropic_agent", "background", "background_mac",
    "bar", "bar_memory", "commands", "config", "direct", "displays", "errors",
    "executor", "gemini_agent", "input_mac", "instructions_store", "labels",
    "live_agent", "mac_apps", "media_budget", "memory_store", "overlay",
    "prompt_extensions", "runtime", "safety", "screen", "screen_capture_kit",
    "skydive", "state_diff", "task_queue", "textutil", "typing_mac", "ui_state",
    "usage", "vision_ocr", "voice", "webrtc_agent", "webrtc_transport", "workflow",
]

hiddenimports = list(LOCAL_MODULES)
datas = []
binaries = []

for module in ("objc", "Foundation", "AppKit", "Quartz", "ScreenCaptureKit",
               "CoreMedia", "Vision", "ApplicationServices", "PyObjCTools"):
    try:
        hiddenimports += collect_submodules(module)
    except Exception:
        pass

for package in ("av", "aiortc", "aioice", "pylibsrtp", "sounddevice", "cryptography",
                "OpenSSL", "mss", "pynput", "websockets", "PIL", "certifi",
                "dotenv", "openai", "anthropic", "httpx", "httpcore", "anyio",
                "pydantic", "sniffio", "h11", "jiter", "distro", "tqdm"):
    try:
        package_datas, package_binaries, package_hidden = collect_all(package)
        datas += package_datas
        binaries += package_binaries
        hiddenimports += package_hidden
    except Exception:
        pass

analysis = Analysis(
    [str(ROOT / "packaging" / "skydive_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(Path(SPECPATH) / "hooks")],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["playwright", "pytest", "matplotlib", "tkinter", "IPython", "notebook"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="Skydive",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
collection = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Skydive",
)
app = BUNDLE(
    collection,
    name="Skydive.app",
    icon=ICON,
    bundle_identifier="com.skydiveclone.app",
    version=VERSION,
    info_plist={
        "CFBundleName": "Skydive",
        "CFBundleDisplayName": "Skydive",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "14.0",
        "NSMicrophoneUsageDescription": "Skydive streams microphone audio to your configured provider only when live microphone mode is enabled.",
        "NSAppleEventsUsageDescription": "Skydive controls apps on this Mac using accessibility and synthetic keyboard/mouse input.",
        "NSAccessibilityUsageDescription": "Skydive reads UI controls and posts mouse/keyboard input for authorized automation tasks.",
    },
)
