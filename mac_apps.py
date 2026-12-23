"""Foreground-app guard and safe app launching (ported from OpenSkydive)."""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from errors import DirectError
from textutil import search_key

# Apps where desktop automation is paused unless handled manually.
RESTRICTED = (
    "terminal",
    "iterm",
    "iterm2",
    "warp",
    "ghostty",
    "kitty",
    "alacritty",
    "script editor",
    "automator",
    "keychain access",
    "passwords",
    "1password",
    "bitwarden",
    "keepassxc",
    "system settings",
    "system preferences",
    "securityagent",
    "loginwindow",
    "openskydive",
    "skydive clone",
)

_APP_NAME = re.compile(r"^[^\W_][\w ()+_.-]{0,79}$", re.UNICODE)
_APP_DIRS = (
    "/Applications",
    "/System/Applications",
    "/System/Applications/Utilities",
    "/System/Library/CoreServices",
    str(Path.home() / "Applications"),
)
_APP_ALIASES = {
    "vscode": ["Visual Studio Code"],
    "vs code": ["Visual Studio Code"],
    "visual studio code": ["Visual Studio Code"],
    "code": ["Visual Studio Code"],
    "antigravity ide": ["Antigravity IDE"],
    "google antigravity": ["Antigravity IDE", "Antigravity"],
    "antigravity": ["Antigravity IDE", "Antigravity"],
}


def restricted_identity(identity: str) -> bool:
    """True when an app name or bundle ID is on the restricted list."""
    clean = search_key(identity)
    if not clean:
        return False
    # Bundle IDs use dots; normalize both sides by search_key above.
    return any(
        clean == item or clean.startswith(item + " ") or clean.endswith(" " + item)
        for item in RESTRICTED
    )


def foreground_identity() -> tuple[str, str]:
    """Return (localized app name, bundle identifier) for the frontmost app."""
    try:
        import AppKit

        app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return ("", "")
        name = str(app.localizedName() or "")
        bundle = str(app.bundleIdentifier() or "")
        return (name, bundle)
    except Exception:
        return ("", "")


def validate_app_name(name: str) -> bool:
    """Regular app names only; no paths, dots, shell text or restricted apps."""
    value = str(name).strip()
    if not value or len(value) > 80 or ".." in value or value.startswith("."):
        return False
    if not _APP_NAME.match(value):
        return False
    return not restricted_identity(value)


def _info(path: str) -> dict:
    try:
        with open(os.path.join(path, "Contents", "Info.plist"), "rb") as handle:
            data = plistlib.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _app_path_from_text(name: str) -> str | None:
    raw = str(name).strip()
    if not (raw.startswith("/") or raw.startswith("~") or raw.lower().endswith(".app")):
        return None
    try:
        candidate = Path(raw).expanduser().resolve()
    except OSError:
        return None
    if candidate.suffix != ".app" or not candidate.is_dir():
        return None
    resolved_dirs = {Path(d).resolve() for d in _APP_DIRS if Path(d).exists()}
    if candidate.parent not in resolved_dirs and not any(
        parent == candidate.parent for parent in resolved_dirs
    ):
        raise DirectError(
            "Only apps installed in Applications or System Applications can be opened by path."
        )
    return str(candidate)


def find_app(name: str) -> str | None:
    """Find an installed .app by filename, display name or common alias."""
    raw = str(name).strip()
    direct = _app_path_from_text(raw)
    if direct is not None:
        return direct
    wanted = raw.casefold()
    normalized = " ".join(raw.casefold().split())
    targets = _APP_ALIASES.get(normalized, [raw])
    candidates: list[str] = []
    for directory in _APP_DIRS:
        try:
            entries = os.listdir(directory)
        except OSError:
            continue
        for entry in entries:
            if entry.endswith(".app"):
                path = os.path.join(directory, entry)
                if os.path.isdir(path):
                    candidates.append(path)
    # Alias targets first (e.g. "Antigravity" -> "Antigravity IDE").
    for target in targets:
        target_cf = target.casefold()
        for path in candidates:
            if Path(path).stem.casefold() == target_cf:
                return path
    if not _APP_ALIASES.get(normalized):
        for path in candidates:
            if Path(path).stem.casefold() == wanted:
                return path
    # Match localized bundle names (e.g. VSCode bundle name is "Code").
    target_keys = {search_key(target) for target in targets}
    wanted_key = search_key(raw)
    for path in candidates:
        info = _info(path)
        names = {
            str(info.get("CFBundleName", "")),
            str(info.get("CFBundleDisplayName", "")),
            Path(path).stem,
            os.path.basename(path)[:-4],
        }
        keys = {search_key(n) for n in names if n}
        if wanted_key in keys or target_keys & keys:
            return path
    return None


def bundle_identifier(path: str) -> str:
    try:
        import AppKit

        bundle = AppKit.NSBundle.bundleWithPath_(path)
        if bundle is not None:
            return str(bundle.bundleIdentifier() or "")
    except Exception:
        pass
    return str(_info(path).get("CFBundleIdentifier", ""))


def _app_names(name: str, path: str, info: dict) -> set[str]:
    names = {
        str(name),
        Path(path).stem,
        str(info.get("CFBundleName", "")),
        str(info.get("CFBundleDisplayName", "")),
    }
    return {" ".join(n.casefold().split()) for n in names if n.strip()}


def _activate_bundle(bundle: str) -> None:
    if not bundle:
        return
    try:
        import AppKit

        for app in AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle):
            try:
                app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
            except Exception:
                pass
    except Exception:
        pass


def _editor_cli(app_path: str) -> str | None:
    """VS Code-family CLI bundled in the app; supports --reuse-window."""
    stem = Path(app_path).stem.casefold()
    if "visual studio code" in stem or "antigravity" in stem or "cursor" in stem:
        for candidate in (
            Path(app_path) / "Contents" / "Resources" / "app" / "bin" / "code",
            Path(app_path) / "Contents" / "Resources" / "app" / "bin" / "antigravity-ide",
            Path(app_path) / "Contents" / "Resources" / "app" / "bin" / "antigravity",
            Path(app_path) / "Contents" / "Resources" / "app" / "bin" / "cursor",
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def _project_path(path: str) -> str:
    raw = str(path).strip()
    if not raw:
        raise DirectError("No project path was provided.")
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise DirectError(f"I couldn't find the project path: {raw}") from exc
    if not (resolved.is_dir() or resolved.is_file()):
        raise DirectError(f"That project path is not a file or folder: {raw}")
    return str(resolved)


def open_app(name: str, path: str | None = None) -> str:
    """Launch an installed app, optionally opening a project/file in it."""
    name = str(name).strip()
    app_path = _app_path_from_text(name) if name else None
    if app_path is None:
        if not validate_app_name(name):
            raise DirectError(
                "Use the name of a regular app, such as TextEdit. This target is unavailable."
            )
        app_path = find_app(name)
        if app_path is None:
            raise DirectError(f"I couldn't open “{name}”. Use its exact name in Applications.")
    info = _info(app_path)
    bundle = bundle_identifier(app_path)
    if bundle and restricted_identity(bundle):
        raise DirectError(f"I couldn't open “{name or app_path}”. This target is unavailable.")
    target = _project_path(path) if path else None
    # VS Code-family editors expose a CLI that sends the folder to the running
    # instance; --reuse-window avoids leaving welcome/extension pages open as
    # extra windows. Fall back to `open -a "<app name>" <path>`.
    open_name = Path(app_path).stem
    cli = _editor_cli(app_path) if target else None
    if cli:
        command = [cli, "--reuse-window", target]
    else:
        command = ["/usr/bin/open", "-a", open_name]
        if target:
            command.append(target)
    try:
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        raise DirectError(f"I couldn't open “{name}”: {exc}") from exc
    # Electron/cold starts can take several seconds. Poll only; synthetic
    # NSRunningApplication activation from a console process can interfere
    # with LaunchServices' own activation.
    names = _app_names(name, app_path, info)
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        current_name, current_bundle = foreground_identity()
        current_key = " ".join(current_name.casefold().split())
        if current_key in names or (bundle and current_bundle == bundle):
            return name or Path(app_path).stem
        time.sleep(0.15)
    raise DirectError(
        "The requested app did not come to the front. I stopped."
        + (f" Project path: {target}" if target else "")
    )


def open_url(url: str) -> str:
    """Open an http/https URL in the default browser."""
    value = str(url).strip()
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise DirectError("Only http(s) URLs can be opened.")
    try:
        subprocess.Popen(["/usr/bin/open", value], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        raise DirectError(f"I couldn't open {value}: {exc}") from exc
    return value
