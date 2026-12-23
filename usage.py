"""Task-local media counters. Count outgoing payloads without keeping their contents."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from errors import AgentError


def _get(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _images(value):
    """Yield base64 length for supported API image blocks, including native tool outputs."""
    if isinstance(value, list):
        for item in value:
            yield from _images(item)
    elif isinstance(value, dict):
        if value.get("type") in ("computer_screenshot", "input_image"):
            url = value["image_url"]
            yield len(url) - url.find(",") - 1
        elif value.get("type") == "image" and "source" in value:
            yield len(value["source"]["data"])
        elif "inlineData" in value:
            yield len(value["inlineData"]["data"])
        else:
            for key in ("input", "output", "messages", "content", "contents", "parts"):
                if key in value:
                    yield from _images(value[key])


@dataclass
class Usage:
    limit: int | None = None
    requests: int = 0
    images: int = 0
    image_bytes: int = 0
    audio_samples: int = 0
    skipped_frames: int = 0
    skipped_samples: int = 0
    reported_tokens: int = 0
    reported_requests: int = 0

    def add_images(self, sizes):
        sizes = list(sizes)
        if self.limit is not None and self.images + len(sizes) > self.limit:
            raise AgentError(
                f"Image budget reached ({self.limit}). Task stopped before sending more images. Check any partial work."
            )
        self.images += len(sizes)
        self.image_bytes += sum(sizes)

    def result(self, response):
        usage = _get(response, "usage") or _get(response, "usageMetadata")
        if not usage:
            return
        total = _get(usage, "total_tokens") or _get(usage, "totalTokenCount")
        if total is None:
            total = sum(
                _get(usage, key) or 0
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                )
            )
        if isinstance(total, int) and total > 0:
            self.reported_tokens += total
            self.reported_requests += 1

    def summary(self):
        fields = [
            f"{self.requests} model requests",
            f"{self.images} images ({self.image_bytes/1024:.1f} KiB base64)",
        ]
        if self.skipped_frames:
            fields.append(f"{self.skipped_frames} duplicate frames skipped")
        if self.audio_samples or self.skipped_samples:
            fields.append(
                f"{self.audio_samples/16000:.1f}s mic sent, {self.skipped_samples/16000:.1f}s suppressed"
            )
        if self.reported_requests:
            fields.append(
                f"{self.reported_tokens:,} provider-reported tokens ({self.reported_requests}/{self.requests} requests)"
            )
        return "  [usage] " + " · ".join(fields)


_current: ContextVar[Usage | None] = ContextVar("task_usage", default=None)


@contextmanager
def measure(limit=None):
    stats = Usage(limit)
    token = _current.set(stats)
    try:
        yield stats
    finally:
        _current.reset(token)


def current_usage():
    return _current.get()


def request(payload, send):
    stats = current_usage()
    if stats is None:
        return send()
    stats.add_images(_images(payload))
    stats.requests += 1
    response = send()
    stats.result(response)
    return response


# -- shared weekly prompt meter ---------------------------------------------
# Local, content-free accounting shared by every prompt (text, voice and
# direct commands). It is not a provider billing feed; it only counts what
# this client sent so the command bar can show weekly usage.
import json as _json
import os as _os
import tempfile as _tempfile
import threading as _threading
import time as _time
from datetime import datetime as _datetime, timezone as _timezone
from pathlib import Path as _Path


def _current_week(now: float | None = None) -> str:
    when = _datetime.now(_timezone.utc) if now is None else _datetime.fromtimestamp(now, _timezone.utc)
    year, week, _ = when.isocalendar()
    return f"{year}-W{week:02d}"


def _meter_path() -> _Path:
    from memory_store import default_state_dir

    return default_state_dir() / "usage_meter.json"


def _number(value, cast=float):
    try:
        return max(cast(0), cast(value))
    except (TypeError, ValueError):
        return cast(0)


class UsageMeter:
    """Persistent weekly meter behind ``/usage`` and prompt bookkeeping."""

    def __init__(self, path: _Path | None = None, weekly_token_budget: int = 0) -> None:
        self.path = _Path(path) if path is not None else _meter_path()
        try:
            self.weekly_token_budget = max(0, int(weekly_token_budget or 0))
        except (TypeError, ValueError):
            self.weekly_token_budget = 0
        self._lock = _threading.RLock()
        self._data = self._load()

    @staticmethod
    def _empty(week: str) -> dict:
        return {
            "week": week,
            "prompts": 0,
            "requests": 0,
            "images": 0,
            "image_bytes": 0,
            "audio_seconds": 0.0,
            "reported_tokens": 0,
            "last_speed": "",
            "speeds": {},
        }

    def _root_path(self) -> _Path:
        parent = _os.environ.get("SKYDIVE_STATE_DIR", "").strip()
        return _Path(parent).expanduser() if parent else self.path.parent

    def _load(self) -> dict:
        week = _current_week()
        raw = None
        try:
            raw = _json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty(week)
        if not isinstance(raw, dict) or raw.get("week") != week:
            return self._empty(week)
        data = self._empty(week)
        data["prompts"] = _number(raw.get("prompts"), int)
        data["requests"] = _number(raw.get("requests"), int)
        data["images"] = _number(raw.get("images"), int)
        data["image_bytes"] = _number(raw.get("image_bytes"), int)
        data["audio_seconds"] = _number(raw.get("audio_seconds"), float)
        data["reported_tokens"] = _number(raw.get("reported_tokens"), int)
        data["last_speed"] = str(raw.get("last_speed") or "")[:24]
        speeds = raw.get("speeds")
        if isinstance(speeds, dict):
            data["speeds"] = {
                str(k)[:24]: _number(v, int) for k, v in list(speeds.items())[:8]
            }
        return data

    def _write(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            _os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        with _tempfile.NamedTemporaryFile(
            mode="w", dir=self.path.parent, delete=False, encoding="utf-8"
        ) as handle:
            tmp = _Path(handle.name)
            try:
                _json.dump(self._data, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                tmp.chmod(0o600)
                tmp.replace(self.path)
            finally:
                tmp.unlink(missing_ok=True)

    def begin_prompt(self, speed: str = "balanced") -> dict:
        """Record prompt submission before any provider work starts."""
        week = _current_week()
        with self._lock:
            if self._data.get("week") != week:
                self._data = self._empty(week)
            self._data["prompts"] += 1
            speed_name = str(speed or "balanced")[:24]
            self._data["last_speed"] = speed_name
            speeds = self._data.setdefault("speeds", {})
            speeds[speed_name] = int(speeds.get(speed_name, 0)) + 1
            try:
                self._write()
            except OSError:
                pass
            return dict(self._data)

    def add(self, stats: Usage) -> None:
        """Merge a finished task's content-free counters into the weekly total."""
        if stats is None:
            return
        with self._lock:
            watch = _current_week()
            if self._data.get("week") != watch:
                self._data = self._empty(watch)
            self._data["requests"] += int(stats.requests or 0)
            self._data["images"] += int(stats.images or 0)
            self._data["image_bytes"] += int(stats.image_bytes or 0)
            self._data["audio_seconds"] = round(
                float(self._data.get("audio_seconds", 0.0))
                + float(stats.audio_samples or 0) / 16000.0,
                2,
            )
            self._data["reported_tokens"] += int(stats.reported_tokens or 0)
            try:
                self._write()
            except OSError:
                pass

    def _data_for_week(self) -> dict:
        with self._lock:
            if self._data.get("week") != _current_week():
                self._data = self._empty(_current_week())
            return dict(self._data)

    def summary(self) -> str:
        data = self._data_for_week()
        tokens = int(data.get("reported_tokens", 0))
        parts = [
            f"{data.get('prompts', 0)} prompt(s)",
            f"{data.get('requests', 0)} model requests",
            f"{data.get('images', 0)} images",
        ]
        if data.get("audio_seconds", 0):
            parts.append(f"{float(data['audio_seconds']):.1f}s mic")
        if self.weekly_token_budget:
            pct = round(100.0 * tokens / self.weekly_token_budget)
            parts.append(f"{tokens:,}/{self.weekly_token_budget:,} tokens ({pct}%)")
        else:
            parts.append(f"{tokens:,} provider tokens")
        return f"Weekly meter [{data.get('week', '')}]: " + " · ".join(parts)

    def command(self, task: str) -> str | None:
        if task.strip().lower() != "/usage":
            return None
        return self.summary()
