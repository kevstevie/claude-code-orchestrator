"""Task plans: a goal split into tasks with dependencies, scheduled as a DAG."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

TASK_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    prompt: str
    depends_on: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        if not isinstance(data, dict):
            raise PlanError("each task must be a table/object")
        allowed = {"id", "title", "prompt", "depends_on", "acceptance"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise PlanError(f"task {data.get('id', '?')!r}: unknown field(s) {', '.join(unknown)}")
        for key in ("id", "title", "prompt"):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise PlanError(f"task {data.get('id', '?')!r}: {key!r} must be a non-empty string")
        return cls(
            id=data["id"],
            title=data["title"].strip(),
            prompt=data["prompt"].strip(),
            depends_on=_str_tuple(data.get("depends_on", []), data["id"], "depends_on"),
            acceptance=_str_tuple(data.get("acceptance", []), data["id"], "acceptance"),
        )

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["depends_on"] = list(self.depends_on)
        out["acceptance"] = list(self.acceptance)
        return out


def _str_tuple(value: Any, task_id: str, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PlanError(f"task {task_id!r}: {key!r} must be a list of strings")
    if key == "depends_on" and len(set(value)) != len(value):
        raise PlanError(f"task {task_id!r}: 'depends_on' lists the same task more than once")
    return tuple(value)


@dataclass(frozen=True)
class Plan:
    goal: str
    tasks: tuple[Task, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        self.validate()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Plan":
        if not isinstance(data, dict):
            raise PlanError("plan must be a table/object")
        unknown = sorted(set(data) - {"goal", "tasks"})
        if unknown:
            raise PlanError(f"unknown plan field(s): {', '.join(unknown)}")
        goal = data.get("goal", "")
        if not isinstance(goal, str):
            raise PlanError("'goal' must be a string")
        raw_tasks = data.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise PlanError("plan needs a non-empty 'tasks' list")
        return cls(goal=goal.strip(), tasks=tuple(Task.from_dict(t) for t in raw_tasks))

    def to_dict(self) -> dict[str, Any]:
        return {"goal": self.goal, "tasks": [t.to_dict() for t in self.tasks]}

    def get(self, task_id: str) -> Task:
        for task in self.tasks:
            if task.id == task_id:
                return task
        raise KeyError(task_id)

    @property
    def ids(self) -> list[str]:
        return [t.id for t in self.tasks]

    def validate(self) -> None:
        seen: set[str] = set()
        for task in self.tasks:
            if not TASK_ID_RE.fullmatch(task.id):
                raise PlanError(
                    f"invalid task id {task.id!r}: use lowercase letters, digits and dashes (max 48)"
                )
            if task.id in seen:
                raise PlanError(f"duplicate task id {task.id!r}")
            seen.add(task.id)
        for task in self.tasks:
            for dep in task.depends_on:
                if dep not in seen:
                    raise PlanError(f"task {task.id!r} depends on unknown task {dep!r}")
                if dep == task.id:
                    raise PlanError(f"task {task.id!r} depends on itself")
        self.topological_order()  # raises on cycles

    def topological_order(self) -> list[Task]:
        """Kahn's algorithm; ties keep the order tasks were declared in."""
        remaining = {t.id: set(t.depends_on) for t in self.tasks}
        order: list[Task] = []
        while remaining:
            ready = [t for t in self.tasks if t.id in remaining and not remaining[t.id]]
            if not ready:
                raise PlanError(f"dependency cycle: these tasks can never run: {', '.join(sorted(remaining))}")
            for task in ready:
                order.append(task)
                del remaining[task.id]
            for deps in remaining.values():
                deps.difference_update(t.id for t in ready)
        return order

    def ready_tasks(self, done: Iterable[str], excluded: Iterable[str]) -> list[Task]:
        """Tasks whose dependencies are all in `done` and that are not in `excluded`."""
        done_set, excluded_set = set(done), set(excluded)
        return [
            t
            for t in self.tasks
            if t.id not in excluded_set and t.id not in done_set and set(t.depends_on) <= done_set
        ]

    def dependents(self, task_id: str) -> list[str]:
        """All tasks that (transitively) depend on `task_id`."""
        result: list[str] = []
        frontier = [task_id]
        while frontier:
            current = frontier.pop()
            for task in self.tasks:
                if current in task.depends_on and task.id not in result:
                    result.append(task.id)
                    frontier.append(task.id)
        return result


def load_plan(path: Path | str) -> Plan:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise PlanError(f"plan file not found: {path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanError(f"could not read {path}: {exc}") from exc
    try:
        data = json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PlanError(f"could not parse {path}: {exc}") from exc
    return Plan.from_dict(data)


def save_plan(plan: Plan, path: Path | str) -> None:
    path = Path(path)
    if path.suffix != ".json":
        raise PlanError("plans are saved as JSON; use a .json file name")
    path.write_text(json.dumps(plan.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
