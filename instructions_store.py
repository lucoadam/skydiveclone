"""Persistent custom instructions loaded into every model prompt."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from config import compose_instructions, instructions_path, load_custom_instructions


class InstructionsStore:
    """Owner-only ``instructions.md`` edited with the ``/instructions`` command."""

    MAX_CHARS = 4000

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else instructions_path()

    def load(self) -> str:
        if self.path == instructions_path():
            return load_custom_instructions()
        if not self.path.is_file():
            return ""
        try:
            return self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def save(self, text: str) -> str:
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("empty instructions")
        if len(clean) > self.MAX_CHARS:
            raise ValueError(f"instructions are limited to {self.MAX_CHARS} characters")
        if not clean.isprintable() and any(
            ch not in "\n\r\t" and not ch.isprintable() for ch in clean
        ):
            raise ValueError("instructions contain unsupported characters")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        with NamedTemporaryFile(
            mode="w", dir=self.path.parent, delete=False, encoding="utf-8"
        ) as handle:
            temp = Path(handle.name)
            try:
                handle.write(clean + "\n")
                handle.flush()
                temp.chmod(0o600)
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)
        return clean

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def rebuild(self, settings) -> str:
        """Refresh settings.instructions immediately after a local edit."""
        env_text = getattr(settings, "env_instructions", "") or ""
        # Settings created directly in tests/callers may hold non-env text.
        if not env_text and getattr(settings, "instructions", ""):
            current_file = self.load()
            direct = str(settings.instructions)
            if current_file and direct.endswith(current_file):
                direct = direct[: -len(current_file)].strip()
            env_text = direct
            settings.env_instructions = env_text
        settings.instructions = compose_instructions(env_text, self.load())
        return settings.instructions

    def summary(self) -> str:
        text = self.load()
        if not text:
            return "No custom instructions saved. Use /instructions <text> to save."
        shown = text if len(text) <= 240 else text[:239].replace("\n", " ") + "…"
        return f"Custom instructions ({len(text)} chars): {shown}"

    def command(self, task: str) -> str | None:
        words = str(task or "").strip().split(maxsplit=1)
        if not words or words[0].lower() != "/instructions":
            return None
        arg = words[1].strip() if len(words) == 2 else ""
        if not arg:
            return self.summary()
        if arg.lower() in ("clear", "reset", "off"):
            self.clear()
            return "Custom instructions cleared."
        if arg.lower().startswith("show"):
            return self.summary()
        try:
            saved = self.save(arg)
        except (OSError, ValueError) as exc:
            return f"Could not save custom instructions: {exc}"
        return f"Custom instructions saved ({len(saved)} chars). They apply to every new prompt."
