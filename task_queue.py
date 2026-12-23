"""Priority task queue for planner milestones, preemption and interruption."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

PENDING = "pending"
IN_PROGRESS = "in_progress"
BLOCKED = "blocked"
DONE = "done"
CANCELLED = "cancelled"

VALID_STATUSES = (PENDING, IN_PROGRESS, BLOCKED, DONE, CANCELLED)


@dataclass
class TaskItem:
    id: int
    title: str
    priority: int = 0
    status: str = PENDING
    note: str = ""
    result: str = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "priority": self.priority,
            "status": self.status,
            "note": self.note,
            "result": self.result,
        }


class TaskQueue:
    """Thread-safe ordered task graph with statuses and priority preemption."""

    def __init__(self, titles: list[str] | None = None) -> None:
        self._lock = threading.RLock()
        self._items: list[TaskItem] = []
        self._next_id = 1
        self.current_task: str = ""
        self.cancelled = False
        for title in titles or []:
            self.add(title)

    def reset(self, titles: list[str] | None = None, *, current_task: str = "") -> None:
        with self._lock:
            self._items = []
            self._next_id = 1
            self.current_task = current_task
            self.cancelled = False
            for title in titles or []:
                self.add(title)

    def restore(self, snapshot: list[dict], *, current_task: str = "") -> None:
        """Restore a saved snapshot after task preemption/resume."""
        with self._lock:
            self._items = []
            self._next_id = 1
            self.current_task = current_task
            self.cancelled = False
            for raw in snapshot or []:
                if not isinstance(raw, dict):
                    continue
                item = TaskItem(
                    id=int(raw.get("id", self._next_id)),
                    title=str(raw.get("title", "Unnamed task"))[:300],
                    priority=int(raw.get("priority", 0)),
                    status=str(raw.get("status", PENDING)),
                    note=str(raw.get("note", ""))[:400],
                    result=str(raw.get("result", ""))[:500],
                )
                if item.status not in VALID_STATUSES:
                    item.status = PENDING
                self._items.append(item)
                self._next_id = max(self._next_id, item.id + 1)

    def add(
        self,
        title: str,
        *,
        priority: int = 0,
        status: str = PENDING,
        note: str = "",
        front: bool = False,
    ) -> TaskItem:
        title = str(title).strip()[:300]
        if not title:
            title = "Unnamed task"
        if status not in VALID_STATUSES:
            status = PENDING
        with self._lock:
            item = TaskItem(self._next_id, title, int(priority), status, str(note)[:400])
            self._next_id += 1
            if front:
                self._items.insert(0, item)
            else:
                self._items.append(item)
            return item

    def preempt(self, title: str, *, priority: int = 1000) -> TaskItem:
        """Push a high-priority task to the front."""
        return self.add(title, priority=priority, front=True)

    def items(self) -> list[TaskItem]:
        with self._lock:
            return [TaskItem(**item.as_dict()) for item in self._items]

    def get(self, item_id: int) -> TaskItem | None:
        with self._lock:
            for item in self._items:
                if item.id == item_id:
                    return item
            return None

    def current(self) -> TaskItem | None:
        with self._lock:
            for item in self._items:
                if item.status == IN_PROGRESS:
                    return item
            for item in self._items:
                if item.status == BLOCKED:
                    return item
            for item in self._items:
                if item.status == PENDING:
                    return item
            return None

    def next_pending(self) -> TaskItem | None:
        """Mark and return the highest-priority pending task."""
        with self._lock:
            pending = [item for item in self._items if item.status == PENDING]
            if not pending:
                return None
            choice = max(pending, key=lambda item: (item.priority, -item.id))
            choice.status = IN_PROGRESS
            return choice

    def start(self) -> TaskItem | None:
        """Ensure exactly one task is in progress; return it."""
        with self._lock:
            current = next((i for i in self._items if i.status == IN_PROGRESS), None)
            if current is not None:
                return current
            return self.next_pending()

    def set_status(
        self,
        item_id: int,
        status: str,
        *,
        note: str | None = None,
        result: str | None = None,
    ) -> TaskItem | None:
        if status not in VALID_STATUSES:
            raise ValueError(f"unknown task status {status!r}")
        with self._lock:
            item = self.get(item_id)
            if item is None:
                return None
            item.status = status
            if note is not None:
                item.note = str(note)[:400]
            if result is not None:
                item.result = str(result)[:500]
            return item

    def block_current(self, note: str = "") -> TaskItem | None:
        with self._lock:
            item = next((i for i in self._items if i.status == IN_PROGRESS), None)
            if item is None:
                item = self.current()
            if item is not None:
                item.status = BLOCKED
                if note:
                    item.note = str(note)[:400]
            return item

    def resume_blocked(self) -> TaskItem | None:
        with self._lock:
            for item in self._items:
                if item.status in (BLOCKED, PENDING):
                    item.status = IN_PROGRESS
                    return item
            return None

    def mark_all_done(self, result: str = "") -> None:
        with self._lock:
            for item in self._items:
                if item.status != CANCELLED:
                    item.status = DONE
                    if result and not item.result:
                        item.result = str(result)[:500]

    def cancel_all(self, note: str = "") -> None:
        with self._lock:
            self.cancelled = True
            for item in self._items:
                if item.status not in (DONE, CANCELLED):
                    item.status = CANCELLED
                    if note:
                        item.note = str(note)[:400]

    def incomplete(self) -> list[TaskItem]:
        return [i for i in self.items() if i.status not in (DONE, CANCELLED)]

    def pending(self) -> list[TaskItem]:
        return [i for i in self.items() if i.status == PENDING]

    def all_done(self) -> bool:
        items = self.items()
        return bool(items) and all(i.status in (DONE, CANCELLED) for i in items)

    def snapshot(self) -> list[dict]:
        return [item.as_dict() for item in self.items()]

    def render(self, max_chars: int = 1400) -> str:
        lines: list[str] = []
        for item in self.items():
            line = f"{item.id}. [{item.status}] {item.title}"
            if item.note:
                line += f" — {item.note}"
            lines.append(line)
            if sum(len(row) + 1 for row in lines) > max_chars:
                lines.append("(more tasks omitted)")
                break
        return "\n".join(lines)


def classify_interruption(message: str) -> str:
    """Classify a mid-task message: cancel, update or preempt."""
    text = str(message).strip().lower()
    if not text:
        return "ignore"
    if text in ("stop", "cancel", "abort", "quit", "never mind", "nevermind", "forget it"):
        return "cancel"
    if text.startswith(("cancel ", "stop ", "abort ")):
        return "cancel"
    if text.startswith(("update ", "change ", "instead ", "replace ", "modify ")):
        return "update"
    return "preempt"
