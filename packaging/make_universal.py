#!/usr/bin/env python3
"""Merge arm64 and x86_64 PyInstaller apps into one universal2 .app with lipo."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MACHO_MAGICS = {
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}


def is_macho(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) in MACHO_MAGICS
    except OSError:
        return False


def archs(path: Path) -> list[str]:
    output = subprocess.check_output(["lipo", "-archs", str(path)], text=True)
    return output.split()


def merge(arm_app: Path, x86_app: Path, output_app: Path) -> None:
    arm_app, x86_app, output_app = arm_app.resolve(), x86_app.resolve(), output_app.resolve()
    if not arm_app.is_dir() or not x86_app.is_dir():
        raise SystemExit("Both architecture app bundles must exist.")
    if output_app.exists():
        shutil.rmtree(output_app)
    output_app.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(arm_app, output_app, symlinks=True)

    merged = 0
    identical = 0
    missing_x86 = []
    non_universal = []
    temp_dir = Path(tempfile.mkdtemp(prefix="skydive-lipo-"))
    try:
        for root, _dirs, files in os.walk(output_app):
            for name in files:
                target = Path(root) / name
                if target.is_symlink():
                    continue
                rel = target.relative_to(output_app)
                counterpart = x86_app / rel
                if not counterpart.exists():
                    if is_macho(target):
                        missing_x86.append(str(rel))
                    continue
                if bool(is_macho(target)) != bool(is_macho(counterpart)):
                    raise SystemExit(f"Architecture file type mismatch: {rel}")
                if not is_macho(target):
                    if target.read_bytes() != counterpart.read_bytes():
                        print(f"note: non-Mach-O differs between builds: {rel}")
                    else:
                        identical += 1
                    continue
                temp = temp_dir / f"merged-{merged}"
                subprocess.run(
                    ["lipo", "-create", str(target), str(counterpart), "-output", str(temp)],
                    check=True,
                )
                mode = target.stat().st_mode
                temp.replace(target)
                os.chmod(target, mode)
                merged += 1
        for root, _dirs, files in os.walk(x86_app):
            for name in files:
                source = Path(root) / name
                rel = source.relative_to(x86_app)
                target = output_app / rel
                if target.exists() or target.is_symlink():
                    continue
                if is_macho(source):
                    missing_x86.append(f"x86-only:{rel}")
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    # Verify every Mach-O binary in the final bundle has both slices.
    for root, _dirs, files in os.walk(output_app):
        for name in files:
            target = Path(root) / name
            if target.is_symlink() or not is_macho(target):
                continue
            found = set(archs(target))
            if not {"arm64", "x86_64"} <= found:
                non_universal.append(f"{target.relative_to(output_app)}: {sorted(found)}")
    if missing_x86:
        raise SystemExit("Mach-O files missing on one architecture:\n" + "\n".join(missing_x86[:40]))
    if non_universal:
        raise SystemExit("Thin binaries remain after lipo:\n" + "\n".join(non_universal[:40]))

    subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", str(output_app)],
        check=True,
    )
    subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(output_app)],
        check=True,
    )
    print(
        f"Universal app ready: {output_app}\n"
        f"  merged Mach-O files: {merged}\n"
        f"  identical data files: {identical}"
    )


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("usage: make_universal.py ARM64.app X86_64.app OUTPUT.app")
    merge(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
