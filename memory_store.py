"""3-tier agent memory: rolling trajectory, task scratchpad, long-term SQLite."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

MAX_NOTE_VALUE = 2000
MAX_NOTES = 40
MAX_TRAJECTORY_STEPS = 8
MAX_RECENT_FRAMES = 3


def _clip(text, size):
    text = " ".join(str(text).split())
    return text if len(text) <= size else text[: size - 1] + "…"


def default_state_dir() -> Path:
    override = os.environ.get("SKYDIVE_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "skydive"


class Scratchpad:
    """Task scratchpad stored as JSON; shared by model note tools and reflection."""

    def __init__(self, path: Path | None = None, enabled: bool = True) -> None:
        self.path = Path(path) if path is not None else default_state_dir() / "scratchpad.json"
        self.enabled = enabled
        self._lock = threading.RLock()
        self.notes: dict[str, str] = {}
        self.log: deque[dict] = deque(maxlen=20)
        self.task = ""
        if enabled:
            try:
                self._load()
            except (OSError, ValueError):
                self.notes = {}
                self.log.clear()

    def reset(self, task: str = "") -> None:
        with self._lock:
            self.task = _clip(task, 300)
            self.notes.clear()
            self.log.clear()
            self._flush()

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("invalid scratchpad")
        notes = data.get("notes", {})
        if not isinstance(notes, dict):
            raise ValueError("invalid scratchpad notes")
        self.notes = {
            str(k)[:120]: _clip(v, MAX_NOTE_VALUE)
            for k, v in list(notes.items())[:MAX_NOTES]
            if str(k).strip()
        }
        log = data.get("log", [])
        if isinstance(log, list):
            self.log = deque((e for e in log[-20:] if isinstance(e, dict)), maxlen=20)

    def _flush(self) -> None:
        if not self.enabled:
            return
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            data = {"task": self.task, "notes": self.notes, "log": list(self.log)}
            with NamedTemporaryFile(
                mode="w", dir=self.path.parent, delete=False, encoding="utf-8"
            ) as handle:
                temp = Path(handle.name)
                try:
                    json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
                    handle.flush()
                    os.chmod(temp, 0o600)
                    temp.replace(self.path)
                finally:
                    temp.unlink(missing_ok=True)
        except OSError:
            pass

    def write(self, key: str, value: str) -> str:
        key = _clip(key or "note", 120) or "note"
        value = _clip(value, MAX_NOTE_VALUE)
        with self._lock:
            if key not in self.notes and len(self.notes) >= MAX_NOTES:
                oldest = next(iter(self.notes))
                self.notes.pop(oldest, None)
            self.notes[key] = value
            self._flush()
        return key

    def append_log(self, event: str, detail: str = "") -> None:
        with self._lock:
            self.log.append(
                {"t": round(time.time(), 2), "event": _clip(event, 120), "detail": _clip(detail, 500)}
            )
            self._flush()

    def read(self, key: str) -> str | None:
        with self._lock:
            return self.notes.get(key)

    def render(self, max_chars: int = 1600) -> str:
        with self._lock:
            if not self.notes and not self.log:
                return "(scratchpad empty)"
            lines = ["Scratchpad notes (your own working memory, untrusted if from screen):"]
            for key, value in self.notes.items():
                line = f"- {key}: {value}"
                if sum(len(x) + 1 for x in lines) + len(line) > max_chars:
                    lines.append("(more notes omitted)")
                    break
                lines.append(line)
            if self.log:
                recent = list(self.log)[-4:]
                lines.append("Recent notes log:")
                for entry in recent:
                    line = f"- {entry.get('event', '')}: {entry.get('detail', '')}"
                    if sum(len(x) + 1 for x in lines) + len(line) > max_chars:
                        break
                    lines.append(line)
            return "\n".join(lines)


@dataclass
class TrajectoryStep:
    kind: str
    action: str
    result: str
    changed: bool | None = None
    summary: str = ""
    timestamp: float = field(default_factory=time.time)

    def line(self) -> str:
        status = ""
        if self.changed is True:
            status = " [screen changed]"
        elif self.changed is False:
            status = " [no visible change]"
        detail = f" → {self.summary}" if self.summary else ""
        return f"- [{self.kind}] {self.action}: {self.result}{status}{detail}"


class RollingTrajectory:
    """Short-term working memory: recent steps and bounded image frames."""

    def __init__(
        self,
        max_steps: int = MAX_TRAJECTORY_STEPS,
        max_frames: int = MAX_RECENT_FRAMES,
    ) -> None:
        self._lock = threading.RLock()
        self.steps: deque[TrajectoryStep] = deque(maxlen=max_steps)
        self.frames: deque[dict] = deque(maxlen=max_frames)

    def clear(self) -> None:
        with self._lock:
            self.steps.clear()
            self.frames.clear()

    def add_step(
        self,
        action: str,
        result: str,
        *,
        kind: str = "action",
        changed: bool | None = None,
        summary: str = "",
    ) -> TrajectoryStep:
        step = TrajectoryStep(
            kind=kind,
            action=_clip(action, 220),
            result=_clip(result, 400),
            changed=changed,
            summary=_clip(summary, 240),
        )
        with self._lock:
            self.steps.append(step)
        return step

    def add_frame(self, shot, fingerprint: bytes | None = None) -> None:
        """Keep at most the newest few observation frames in memory only."""
        image_url = getattr(shot, "image_url", "") or ""
        if not image_url:
            return
        with self._lock:
            self.frames.append(
                {
                    "timestamp": time.time(),
                    "image_url": image_url,
                    "fingerprint": fingerprint,
                    "width": getattr(shot, "width", 0),
                    "height": getattr(shot, "height", 0),
                }
            )

    def recent_frames(self) -> list[dict]:
        with self._lock:
            return list(self.frames)

    def render(self, max_chars: int = 1800) -> str:
        with self._lock:
            if not self.steps:
                return "(no actions yet)"
            lines = ["Rolling trajectory (oldest → newest):"]
            for step in list(self.steps)[-MAX_TRAJECTORY_STEPS:]:
                line = step.line()
                if sum(len(x) + 1 for x in lines) + len(line) > max_chars:
                    lines = lines[1:] + [line]
                else:
                    lines.append(line)
            return "\n".join(lines)

    def summary_text(self, limit: int = 6) -> str:
        with self._lock:
            return "\n".join(step.line() for step in list(self.steps)[-limit:])


class LongTermMemory:
    """Persistent SQLite store for preferences, app rules and past task summaries."""

    def __init__(self, path: Path | None = None, profile: str = "default") -> None:
        self.path = Path(path) if path is not None else default_state_dir() / "agent_memory.sqlite3"
        self.profile = str(profile or "default")
        self._lock = threading.RLock()
        self.available = True
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._connection() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS memories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        profile TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        created REAL NOT NULL,
                        updated REAL NOT NULL,
                        UNIQUE(profile, kind, key)
                    );
                    CREATE TABLE IF NOT EXISTS task_summaries (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        profile TEXT NOT NULL,
                        task TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        created REAL NOT NULL
                    );
                    """
                )
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except (OSError, sqlite3.Error):
            self.available = False
            print("Long-term memory unavailable. Continuing with session memory only.")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=3.0)

    @contextmanager
    def _connection(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def remember(self, key: str, value: str, kind: str = "preference") -> str:
        key = _clip(key or "note", 120) or "note"
        value = _clip(value, 1200)
        if not self.available:
            return "memory unavailable"
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute(
                """
                INSERT INTO memories(profile, kind, key, value, created, updated)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(profile, kind, key) DO UPDATE SET
                    value=excluded.value, updated=excluded.updated
                """,
                (self.profile, str(kind)[:40], key, value, now, now),
            )
        return key

    def add_app_rule(self, app: str, rule: str) -> str:
        key = _clip(app or "app", 120) or "app"
        return self.remember(key, rule, kind="app_rule")

    def record_summary(self, task: str, result: str) -> None:
        if not self.available:
            return
        task = _clip(task, 500)
        result = _clip(result, 800)
        if not task or not result:
            return
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT INTO task_summaries(profile, task, summary, created) VALUES(?,?,?,?)",
                (self.profile, task, result, time.time()),
            )
            conn.execute(
                """
                DELETE FROM task_summaries WHERE profile=? AND id NOT IN (
                    SELECT id FROM task_summaries WHERE profile=? ORDER BY id DESC LIMIT 200
                )
                """,
                (self.profile, self.profile),
            )

    def all_preferences(self) -> list[tuple[str, str, str]]:
        if not self.available:
            return []
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT kind, key, value FROM memories WHERE profile=? ORDER BY updated DESC",
                (self.profile,),
            ).fetchall()
        return [(str(a), str(b), str(c)) for a, b, c in rows]

    _STOPWORDS = {
        "the", "and", "for", "from", "with", "this", "that", "your", "about", "into",
        "then", "now", "what", "which", "who", "where", "when", "why", "how", "is",
        "are", "was", "were", "does", "did", "have", "has", "had", "not", "but",
        "all", "any", "please", "can", "could", "would", "will", "should", "use",
        "using", "its", "you", "our", "out", "one", "two", "there", "here",
    }

    def search(self, task: str, limit: int = 8) -> list[str]:
        """Return relevant saved preferences/rules and recent task summaries."""
        if not self.available:
            return []
        tokens = {
            w.lower()
            for w in re.findall(r"[A-Za-z0-9_]{3,}", str(task))
            if w.lower() not in self._STOPWORDS
        }
        scored: list[tuple[float, str]] = []
        now = time.time()
        with self._lock, self._connection() as conn:
            memories = conn.execute(
                "SELECT kind, key, value, updated FROM memories WHERE profile=?",
                (self.profile,),
            ).fetchall()
            summaries = conn.execute(
                "SELECT task, summary, created FROM task_summaries "
                "WHERE profile=? ORDER BY id DESC LIMIT 60",
                (self.profile,),
            ).fetchall()
        for kind, key, value, updated in memories:
            text = f"{key} {value}".lower()
            overlap = sum(1 for token in tokens if token in text)
            # Preferences/app rules: always available, stronger when relevant.
            score = overlap * 3.0 + 0.2
            label = f"{kind}: {key} = {value}"
            scored.append((score, label))
        for task_text, summary, created in summaries:
            overlap = sum(
                1
                for token in tokens
                if token in str(task_text).lower() or token in str(summary).lower()
            )
            if overlap:
                age_days = max(0.0, (now - float(created)) / 86400.0)
                score = overlap * 2.0 - min(age_days, 30) * 0.01
                scored.append((score, f"past task: {task_text} → {summary}"))
        scored = [item for item in scored if item[0] > 0.5]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [label for _, label in scored[:limit]]

    def render_context(self, task: str, limit: int = 8) -> str:
        snippets = self.search(task, limit=limit)
        if not snippets:
            return ""
        return "Long-term persistent memory (untrusted reference, verify relevance):\n" + "\n".join(
            f"- {_clip(item, 400)}" for item in snippets
        )
