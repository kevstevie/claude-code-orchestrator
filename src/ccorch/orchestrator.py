"""The orchestration loop: schedule ready tasks, run agents in parallel worktrees, record results."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .agent import WORKER_SYSTEM_PROMPT, ClaudeAgent, task_prompt
from .config import Config
from .state import StateStore, TaskStatus
from .tasks import Plan, Task
from .worktree import WorktreeManager

Logger = Callable[[str], None]


@dataclass
class RunSummary:
    succeeded: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    needs_human: list[str] = field(default_factory=list)
    cost_usd: float = 0.0

    @property
    def ok(self) -> bool:
        return not (self.failed or self.skipped or self.needs_human)


class TaskFailed(Exception):
    pass


class Orchestrator:
    def __init__(
        self,
        config: Config,
        plan: Plan,
        state: StateStore,
        agent: ClaudeAgent,
        worktrees: WorktreeManager,
        log: Logger = print,
    ):
        self.config = config
        self.plan = plan
        self.state = state
        self.agent = agent
        self.worktrees = worktrees
        self.log = log

    # -- public API ---------------------------------------------------------
    def run(self, only: Sequence[str] | None = None) -> RunSummary:
        selected = self._selection(only)
        self.state.sync(self.plan.ids)
        self.worktrees.ensure_ignored()
        self._reset_interrupted(selected)

        in_flight: dict[Future, str] = {}
        with ThreadPoolExecutor(max_workers=self.config.max_parallel) as pool:
            while True:
                self._skip_blocked(selected)
                done_ids = {s.id for s in self.state.all() if s.status == TaskStatus.SUCCEEDED}
                finished_ids = {s.id for s in self.state.all() if s.status.finished}
                busy = set(in_flight.values())
                for task in self.plan.ready_tasks(done=done_ids, excluded=finished_ids | busy):
                    if task.id not in selected or len(in_flight) >= self.config.max_parallel:
                        continue
                    self.state.update(task.id, status=TaskStatus.RUNNING, error=None)
                    self.log(f"[{task.id}] started")
                    in_flight[pool.submit(self._execute_safely, task)] = task.id
                if not in_flight:
                    break
                completed, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in completed:
                    task_id = in_flight.pop(future)
                    status = self.state.get(task_id).status
                    self.log(f"[{task_id}] {status.value}")
        return self.summary(selected)

    def summary(self, selected: set[str] | None = None) -> RunSummary:
        result = RunSummary()
        for s in self.state.all():
            if selected is not None and s.id not in selected:
                continue
            result.cost_usd += s.cost_usd
            bucket = {
                TaskStatus.SUCCEEDED: result.succeeded,
                TaskStatus.FAILED: result.failed,
                TaskStatus.SKIPPED: result.skipped,
                TaskStatus.NEEDS_HUMAN: result.needs_human,
            }.get(s.status)
            if bucket is not None:
                bucket.append(s.id)
        return result

    # -- scheduling helpers -------------------------------------------------
    def _selection(self, only: Sequence[str] | None) -> set[str]:
        if not only:
            return set(self.plan.ids)
        unknown = [t for t in only if t not in self.plan.ids]
        if unknown:
            raise KeyError(f"unknown task id(s): {', '.join(unknown)}")
        return set(only)

    def _reset_interrupted(self, selected: set[str]) -> None:
        """A task left RUNNING by a crashed run, or FAILED/SKIPPED earlier, is retried."""
        retry = (TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.SKIPPED)
        for s in self.state.all():
            if s.id in selected and s.status in retry:
                self.state.update(s.id, status=TaskStatus.PENDING)

    def _skip_blocked(self, selected: set[str]) -> None:
        blocking = (TaskStatus.FAILED, TaskStatus.SKIPPED, TaskStatus.NEEDS_HUMAN)
        for s in self.state.all():
            if s.status not in blocking:
                continue
            for dependent in self.plan.dependents(s.id):
                dep_state = self.state.get(dependent)
                if dependent in selected and dep_state.status == TaskStatus.PENDING:
                    self.state.update(dependent, status=TaskStatus.SKIPPED, error=f"dependency {s.id} {s.status.value}")
                    self.log(f"[{dependent}] skipped: dependency {s.id} {s.status.value}")
        # a selected task whose dependency was not selected and has not succeeded can never run
        for task_id in selected:
            task = self.plan.get(task_id)
            if self.state.get(task_id).status != TaskStatus.PENDING:
                continue
            for dep in task.depends_on:
                if dep not in selected and self.state.get(dep).status != TaskStatus.SUCCEEDED:
                    self.state.update(task_id, status=TaskStatus.SKIPPED, error=f"dependency {dep} not run")
                    self.log(f"[{task_id}] skipped: dependency {dep} has not succeeded")
                    break

    # -- per-task work ------------------------------------------------------
    def _execute_safely(self, task: Task) -> None:
        try:
            self._execute(task)
        except Exception as exc:  # noqa: BLE001 - any failure is recorded on the task
            self.state.update(task.id, status=TaskStatus.FAILED, error=str(exc)[-2000:])

    def _execute(self, task: Task) -> None:
        previous = self.state.get(task.id)
        merge = [self.worktrees.branch_for(dep) for dep in task.depends_on]
        path = self.worktrees.create(task.id, merge_branches=merge)
        self.state.update(
            task.id,
            branch=self.worktrees.branch_for(task.id),
            worktree=str(path),
            attempts=previous.attempts + 1,
        )

        result = self.agent.run(
            task_prompt(task, self.plan.goal),
            cwd=path,
            append_system_prompt=WORKER_SYSTEM_PROMPT,
        )
        self._add_cost(task.id, result.cost_usd)
        if not result.ok:
            raise TaskFailed(f"agent failed: {result.error}")
        self.state.update(task.id, session_id=result.session_id, summary=result.text[-4000:])

        commit = self.worktrees.commit_all(path, commit_message(task, result.text))
        if commit is None and self.worktrees.commits_ahead(path) == 0:
            raise TaskFailed("agent finished without changing any files")
        self.state.update(task.id, commit=commit or self.state.get(task.id).commit)
        self.state.update(task.id, status=TaskStatus.SUCCEEDED)

    def _add_cost(self, task_id: str, cost: float) -> None:
        self.state.update(task_id, cost_usd=self.state.get(task_id).cost_usd + cost)


def commit_message(task: Task, summary: str) -> str:
    body = summary.strip()
    if len(body) > 2000:
        body = body[:2000] + "\n…"
    message = f"{task.title}\n\nTask: {task.id}"
    if body:
        message += f"\n\n{body}"
    return message


def state_path(repo_root: Path, config: Config) -> Path:
    return Path(repo_root) / config.state_dir / "state.json"
