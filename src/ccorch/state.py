"""Persistent run state, so an interrupted run can be resumed."""

from __future__ import annotations

import fcntl
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"  # a dependency did not succeed
    NEEDS_HUMAN = "needs_human"  # review never approved within the allowed fix rounds

    @property
    def finished(self) -> bool:
        return self in (TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.SKIPPED, TaskStatus.NEEDS_HUMAN)


@dataclass
class TaskState:
    id: str
    status: TaskStatus = TaskStatus.PENDING
    branch: str | None = None
    worktree: str | None = None
    session_id: str | None = None
    commit: str | None = None
    start_commit: str | None = None  # where the task branch started (base + merged dependencies)
    cost_usd: float = 0.0
    attempts: int = 0
    error: str | None = None
    summary: str | None = None
    issue_number: int | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    review_rounds: int = 0
    review_approved: bool | None = None
    verify_passed: bool | None = None
    verify_rounds: int = 0
    # token counts summed over every claude run for the task (see agent.Usage)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskState":
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in known}
        values["status"] = TaskStatus(values.get("status", "pending"))
        for name in TOKEN_FIELDS:  # sums that a hand-edited file may have broken
            value = values.get(name, 0)
            values[name] = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
        return cls(**values)


TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens")


class StateError(RuntimeError):
    pass


class RunLocked(StateError):
    pass


@contextmanager
def run_lock(state_dir: Path | str) -> Iterator[None]:
    """Hold an exclusive lock for the duration of a run, so two runs never share worktrees."""
    path = Path(state_dir) / "run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunLocked(f"another ccorch run holds {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


class StateStore:
    """JSON file of TaskState records. Thread-safe; writes are atomic."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._tasks: dict[str, TaskState] = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                items = data["tasks"]
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                raise StateError(f"state file {self.path} is corrupt ({exc}); move it away to start fresh") from exc
            for item in items:
                state = TaskState.from_dict(item)
                self._tasks[state.id] = state

    def sync(self, task_ids: Iterable[str]) -> None:
        """Make sure every task in the plan has a record, keeping existing ones."""
        with self._lock:
            for task_id in task_ids:
                self._tasks.setdefault(task_id, TaskState(id=task_id))
            self.save()

    def get(self, task_id: str) -> TaskState:
        """A snapshot of the task's state; later updates do not change it."""
        with self._lock:
            return replace(self._tasks.setdefault(task_id, TaskState(id=task_id)))

    def all(self) -> list[TaskState]:
        with self._lock:
            return [replace(s) for s in self._tasks.values()]

    def update(self, task_id: str, **changes: Any) -> TaskState:
        with self._lock:
            state = self._tasks.setdefault(task_id, TaskState(id=task_id))
            for key, value in changes.items():
                if not hasattr(state, key):
                    raise AttributeError(f"TaskState has no field {key!r}")
                setattr(state, key, value)
            state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.save()
            return replace(state)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"tasks": [s.to_dict() for s in self._tasks.values()]}
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
