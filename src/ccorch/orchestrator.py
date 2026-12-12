"""The orchestration loop: schedule ready tasks, run agents in parallel worktrees, record results."""

from __future__ import annotations

import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .agent import WORKER_SYSTEM_PROMPT, ClaudeAgent, Usage, fix_prompt, task_prompt
from .config import Config
from .github import GitHubClient, Ref, issue_body, pr_body
from .review import Reviewer, ReviewVerdict, format_review_comment
from .state import StateStore, TaskState, TaskStatus, run_lock
from .tasks import Plan, Task
from .verify import Verifier, VerifyResult, describe, format_verify_comment, verify_fix_prompt
from .worktree import WorktreeManager

Logger = Callable[[str], None]


@dataclass
class RunSummary:
    succeeded: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    needs_human: list[str] = field(default_factory=list)
    not_run: list[str] = field(default_factory=list)  # still pending, e.g. after the budget ran out
    cost_usd: float = 0.0  # recorded cost of the selected tasks, including earlier runs
    run_cost_usd: float = 0.0  # spent by this run
    budget_reached: bool = False

    @property
    def ok(self) -> bool:
        return not (self.failed or self.skipped or self.needs_human or self.not_run)


class TaskFailed(Exception):
    pass


class BudgetReached(Exception):
    """The run's max_total_cost_usd is spent; the task stops before its next paid step."""


class Orchestrator:
    def __init__(
        self,
        config: Config,
        plan: Plan,
        state: StateStore,
        agent: ClaudeAgent,
        worktrees: WorktreeManager,
        github: GitHubClient | None = None,
        reviewer: Reviewer | None = None,
        log: Logger = print,
        verifier: Verifier | None = None,
    ):
        self.config = config
        self.plan = plan
        self.state = state
        self.agent = agent
        self.worktrees = worktrees
        self.github = github
        self.reviewer = reviewer
        self.log = log
        self.verifier = verifier
        # per task: untracked files the verify command produced, kept out of later commits
        self._artifacts: dict[str, set[str]] = {}
        self._verify_reasons: dict[str, str] = {}  # per task: why verification stopped
        self._run_spent = 0.0  # what this run has spent, added up as costs come in
        self._spent_lock = threading.Lock()

    # -- public API ---------------------------------------------------------
    def run(self, only: Sequence[str] | None = None) -> RunSummary:
        selected = self._selection(only)
        with run_lock(self.state.path.parent):
            return self._run(selected, explicit=bool(only))

    def _run(self, selected: set[str], explicit: bool) -> RunSummary:
        self.state.sync(self.plan.ids)
        self.worktrees.ensure_ignored(extra_dirs=[self.config.state_dir])
        if self.github and self.config.github.ready_when_approved and not self.reviewer:
            self.log("warning: github.ready_when_approved does nothing while the review is disabled")
        if self.github:
            self.github.ensure_labels()
        self._reset_interrupted(selected, explicit)
        with self._spent_lock:
            self._run_spent = 0.0

        in_flight: dict[Future, str] = {}
        announced = False
        with ThreadPoolExecutor(max_workers=self.config.max_parallel) as pool:
            while True:
                self._skip_blocked(selected)
                done_ids = {s.id for s in self.state.all() if s.status == TaskStatus.SUCCEEDED}
                finished_ids = {s.id for s in self.state.all() if s.status.finished}
                busy = set(in_flight.values())
                if self.budget_reached():
                    if not announced:
                        announced = True
                        self.log(f"budget reached: ${self.run_cost():.2f} of ${self.config.max_total_cost_usd:.2f} "
                                 "spent; no new tasks will start")
                    if not in_flight:
                        break
                ready = [] if self.budget_reached() else self.plan.ready_tasks(done=done_ids, excluded=finished_ids | busy)
                for task in ready:
                    if task.id not in selected or len(in_flight) >= self.config.max_parallel:
                        continue
                    self.state.update(task.id, status=TaskStatus.RUNNING)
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

    # -- budget -------------------------------------------------------------
    def run_cost(self) -> float:
        """What the current (or last) run has spent, all tasks together."""
        with self._spent_lock:
            return self._run_spent

    def budget_reached(self) -> bool:
        limit = self.config.max_total_cost_usd
        # a cent-level tolerance keeps float sums like 0.01 + 0.02 from missing a cap of 0.03
        return limit is not None and self.run_cost() >= limit - 1e-9

    def _check_budget(self, step: str) -> None:
        if self.budget_reached():
            raise BudgetReached(f"stopped before {step}: the run budget of ${self.config.max_total_cost_usd:.2f} "
                                f"was reached (${self.run_cost():.2f} spent)")

    def summary(self, selected: set[str] | None = None) -> RunSummary:
        result = RunSummary(run_cost_usd=self.run_cost(), budget_reached=self.budget_reached())
        for s in self.state.all():
            if selected is not None and s.id not in selected:
                continue
            result.cost_usd += s.cost_usd
            bucket = {
                TaskStatus.SUCCEEDED: result.succeeded,
                TaskStatus.FAILED: result.failed,
                TaskStatus.SKIPPED: result.skipped,
                TaskStatus.NEEDS_HUMAN: result.needs_human,
                TaskStatus.PENDING: result.not_run,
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

    def _reset_interrupted(self, selected: set[str], explicit: bool) -> None:
        """Decide what this run retries.

        RUNNING left by a crashed run, FAILED and SKIPPED are retried. NEEDS_HUMAN waits for a
        person and is only retried when named with --only (or after `ccorch reset`).
        """
        retry = {TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.SKIPPED}
        if explicit:
            retry.add(TaskStatus.NEEDS_HUMAN)
        for s in self.state.all():
            if s.status == TaskStatus.RUNNING and s.id not in selected:
                self.state.update(s.id, status=TaskStatus.PENDING)  # stale from a crash
            elif s.id in selected and s.status in retry:
                self.state.update(s.id, status=TaskStatus.PENDING)
            elif s.id in selected and explicit and s.status == TaskStatus.SUCCEEDED:
                self.log(f"[{s.id}] already succeeded; use `ccorch reset {s.id}` to run it again")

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
                dep_status = self.state.get(dep).status
                if dep not in selected and dep_status != TaskStatus.SUCCEEDED:
                    reason = f"dependency {dep} is {dep_status.value} and not part of this run"
                    self.state.update(task_id, status=TaskStatus.SKIPPED, error=reason)
                    self.log(f"[{task_id}] skipped: {reason}")
                    break

    # -- per-task work ------------------------------------------------------
    def _execute_safely(self, task: Task) -> None:
        try:
            self._execute(task)
        except BudgetReached as exc:
            # committed work is kept; the next `ccorch run` resumes after it
            self.state.update(task.id, status=TaskStatus.PENDING, error=str(exc))
            self.log(f"[{task.id}] {exc}")
        except Exception as exc:  # noqa: BLE001 - any failure is recorded on the task
            self.state.update(task.id, status=TaskStatus.FAILED, error=str(exc)[-2000:])

    def _execute(self, task: Task) -> None:
        previous = self.state.get(task.id)
        merge = [self.worktrees.branch_for(dep) for dep in task.depends_on]
        path = self.worktrees.create(
            task.id,
            merge_branches=merge,
            # only bring back work this state knows about, so a new plan reusing an id starts fresh
            restore_from_remote=self.github is not None and previous.commit is not None,
            start_commit=previous.start_commit,
        )
        self.state.update(
            task.id,
            branch=self.worktrees.branch_for(task.id),
            worktree=str(path),
            start_commit=self.worktrees.start_commit(task.id),
            attempts=previous.attempts + 1,
            verify_passed=None,
            verify_rounds=0,
        )
        if self.github and previous.issue_number is None:
            issue = self.github.find_task_issue(task.id) or self.github.create_issue(
                task.title, issue_body(task, self.plan.goal)
            )
            self.state.update(task.id, issue_number=issue.number)
            self.log(f"[{task.id}] issue #{issue.number}")

        if previous.commit and self.worktrees.commits_ahead(path) > 0:
            # The agent already finished in an earlier attempt (publishing or review failed after
            # it); don't pay for the work again. `ccorch reset` forces a fresh agent run.
            self.log(f"[{task.id}] agent work already committed; resuming after it")
            self.worktrees.discard_uncommitted(path)
            summary = previous.summary or ""
        else:
            summary = self._run_agent(task, path, previous)
        try:
            verified = self._verify_loop(task, path)
        except (TaskFailed, BudgetReached):
            if self.github:  # still show the work (and any fix commits) in a PR; publishing is free
                self._best_effort(task, "publish", lambda: self._publish(task, path, summary))
            raise
        if self.github:
            # a failed verification is still published, so a person can see the work in the PR
            self._publish(task, path, summary)
        if verified is not None:
            self._comment(task, self._verify_comment(task, verified))
            if not verified.ok:
                self.state.update(task.id, status=TaskStatus.NEEDS_HUMAN)
                return
        if self.reviewer:
            if not self._review_loop(task, path):
                self.state.update(task.id, status=TaskStatus.NEEDS_HUMAN)
                return
            self._mark_ready(task)
        self.state.update(task.id, status=TaskStatus.SUCCEEDED, error=None)

    def _run_agent(self, task: Task, path: Path, previous: TaskState) -> str:
        prompt = task_prompt(task, self.plan.goal)
        if previous.attempts:
            # Uncommitted edits from a crashed or failed attempt are not trusted; committed work is kept.
            if self.worktrees.discard_uncommitted(path):
                self.log(f"[{task.id}] discarded uncommitted changes from the previous attempt")
            prompt = retry_note(previous.error) + prompt

        result = self.agent.run(
            prompt,
            cwd=path,
            label=(task.id, "worker"),
            resume=self._resumable(previous.session_id),
            append_system_prompt=WORKER_SYSTEM_PROMPT,
        )
        self._add_cost(task.id, result.cost_usd, result.usage)
        if result.session_id:
            self.state.update(task.id, session_id=result.session_id)
        if not result.ok:
            raise TaskFailed(f"agent failed: {result.error}")
        self.state.update(task.id, summary=result.text[-4000:])

        self.worktrees.commit_all(path, commit_message(task, result.text))
        if self.worktrees.commits_ahead(path) == 0:
            raise TaskFailed("agent finished without changing any files")
        # the agent may also have committed by itself, so record HEAD rather than our own commit
        self.state.update(task.id, commit=self.worktrees.head(path))
        return result.text

    def _review_loop(self, task: Task, path: Path) -> bool:
        """Review, let the worker fix, re-review. Returns True once a review approves."""
        max_rounds = self.config.review.max_fix_rounds
        round_number = 0
        while True:
            round_number += 1
            self._check_budget("the review")
            verdict = self.reviewer.review(
                task, self.worktrees.diff(path), path, self.plan.goal, verification=self._verification_note()
            )
            self._add_cost(task.id, verdict.cost_usd, verdict.usage)
            if self.worktrees.discard_uncommitted(path):
                # the reviewer is read-only; anything it changed is thrown away and not trusted
                verdict = ReviewVerdict(False, "The reviewer modified files, which it must not do.",
                                        cost_usd=verdict.cost_usd, error=True, usage=verdict.usage)
            self.state.update(task.id, review_rounds=round_number, review_approved=verdict.approved)
            outcome = "approved" if verdict.approved else ("error" if verdict.error else "changes requested")
            self.log(f"[{task.id}] review {round_number}: {outcome}")
            self._comment(task, format_review_comment(verdict, round_number, max_rounds))
            if verdict.approved:
                return True
            if verdict.error:
                self.state.update(task.id, error=f"review failed: {verdict.summary}")
                return False
            if round_number > max_rounds:
                self.state.update(task.id, error=f"review not approved: {verdict.summary}")
                return False
            self._check_budget("addressing the review")
            session = self._resumable(self.state.get(task.id).session_id)
            fix = self.agent.run(
                fix_prompt(task, verdict.comments, verdict.summary, include_task=session is None),
                cwd=path,
                label=(task.id, "fix"),
                resume=session,
                append_system_prompt=WORKER_SYSTEM_PROMPT,
            )
            self._add_cost(task.id, fix.cost_usd, fix.usage)
            if fix.session_id:
                self.state.update(task.id, session_id=fix.session_id)
            if not fix.ok:
                raise TaskFailed(f"agent failed while addressing review: {fix.error}")
            before = self.worktrees.head(path)
            self._drop_artifacts(task, path)
            self.worktrees.commit_all(path, f"Address review for {task.id} (round {round_number})")
            if self.worktrees.head(path) == before:
                self.state.update(task.id, error="the agent changed nothing in response to the review")
                return False
            self.state.update(task.id, commit=self.worktrees.head(path))
            try:
                verified = self._verify_loop(task, path)
            finally:
                if self.github:  # the PR must show the fix commits even when verification stops
                    self.worktrees.push(path, task.id)
            if verified is not None and not verified.ok:
                self._comment(task, self._verify_comment(task, verified))
                return False

    # -- verification -------------------------------------------------------
    def _verify_loop(self, task: Task, path: Path) -> VerifyResult | None:
        """Run the verify command and let the worker fix failures, up to verify.max_fix_rounds.

        Returns the last result (None when no command is configured). On failure the task error
        says why; the caller decides what that means for the task.
        """
        if self.verifier is None:
            return None
        command = self.verifier.command_text
        max_rounds = self.config.verify.max_fix_rounds
        fixes = 0
        while True:
            result = self.verifier.run(task.id, path)
            self._clean_after_verify(task, path)
            self.state.update(task.id, verify_passed=result.ok)
            self.log(f"[{task.id}] verify: {describe(result, command)}")
            if result.ok:
                return result
            if result.could_not_start:
                return self._verify_stop(task, result, "Check `verify.command` in the config.")
            if fixes >= max_rounds:
                return self._verify_stop(
                    task, result, f"The worker could not make it pass within {max_rounds} fix round(s)."
                )
            self._check_budget("fixing the verification")
            fixes += 1
            state = self.state.get(task.id)
            round_total = state.verify_rounds + 1
            self.state.update(task.id, verify_rounds=round_total)
            session = self._resumable(state.session_id)
            fix = self.agent.run(
                verify_fix_prompt(task, command, result, include_task=session is None),
                cwd=path,
                label=(task.id, "verify-fix"),
                resume=session,
                append_system_prompt=WORKER_SYSTEM_PROMPT,
            )
            self._add_cost(task.id, fix.cost_usd, fix.usage)
            if fix.session_id:
                self.state.update(task.id, session_id=fix.session_id)
            if not fix.ok:
                raise TaskFailed(f"agent failed while fixing the verification: {fix.error}")
            before = self.worktrees.head(path)
            self._drop_artifacts(task, path)
            self.worktrees.commit_all(path, f"Fix verification for {task.id} (round {round_total})")
            if self.worktrees.head(path) == before:
                return self._verify_stop(task, result, "The worker changed nothing to fix it.")
            self.state.update(task.id, commit=self.worktrees.head(path))

    def _verify_stop(self, task: Task, result: VerifyResult, reason: str) -> VerifyResult:
        assert self.verifier is not None
        self._verify_reasons[task.id] = reason
        self.state.update(
            task.id, error=f"verification failed: {describe(result, self.verifier.command_text)}. {reason}"
        )
        return result

    def _clean_after_verify(self, task: Task, path: Path) -> None:
        """Throw away what the verify command wrote, so the next commit holds only the agent's work."""
        changed = self.worktrees.changed_paths(path)
        if not changed:
            return
        untracked = self.worktrees.untracked(path)
        self._artifacts.setdefault(task.id, set()).update(untracked)
        modified = [p for p in changed if p not in untracked]
        if modified:
            # e.g. a formatter or a snapshot update: the committed tree is not the one that passed
            self.log(f"[{task.id}] warning: the verify command changed tracked files, which were reverted: "
                     + ", ".join(modified[:5]) + (" ..." if len(modified) > 5 else ""))
        self.worktrees.discard_uncommitted(path)

    def _drop_artifacts(self, task: Task, path: Path) -> None:
        """Delete files the verify command is known to produce when an agent run left them behind."""
        known = self._artifacts.get(task.id)
        if not known:
            return
        for name in sorted(self.worktrees.untracked(path) & known):
            (path / name).unlink(missing_ok=True)

    def _verify_comment(self, task: Task, result: VerifyResult) -> str:
        assert self.verifier is not None
        reason = ""
        if not result.ok:
            reason = f"{self._verify_reasons.get(task.id, '')} This needs a human decision.".strip()
        return format_verify_comment(result, self.verifier.command_text, reason)

    def _verification_note(self) -> str:
        if self.verifier is None:
            return ""
        return f"`{self.verifier.command_text}` passed in this branch's working directory."

    def _best_effort(self, task: Task, what: str, action: Callable[[], object]) -> None:
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - the original failure matters more
            self.log(f"[{task.id}] could not {what}: {exc}")

    def _mark_ready(self, task: Task) -> None:
        """Mark an approved draft PR ready for review, when configured. Best effort."""
        gh = self.config.github
        pr_number = self.state.get(task.id).pr_number
        if not (self.github and gh.draft and gh.ready_when_approved and pr_number is not None):
            return
        try:
            open_dependencies = [
                d for d in task.depends_on
                if self.github.find_open_pr(self.worktrees.branch_for(d)) is not None
            ]
            if open_dependencies:
                # ready-for-review before the dependencies merge invites merging out of order
                self.log(f"[{task.id}] PR #{pr_number} left as draft until {', '.join(open_dependencies)} merge")
                return
            self.github.mark_ready(pr_number)
            self.log(f"[{task.id}] PR #{pr_number} marked ready for review")
        except Exception as exc:  # noqa: BLE001
            self.log(f"[{task.id}] could not mark PR #{pr_number} ready: {exc}")

    def _comment(self, task: Task, body: str) -> None:
        """Post on the task's PR. Best effort: a failed comment must not throw away a paid review."""
        pr_number = self.state.get(task.id).pr_number
        if not (self.github and pr_number is not None):
            return
        try:
            self.github.comment_pr(pr_number, body)
        except Exception as exc:  # noqa: BLE001
            self.log(f"[{task.id}] could not comment on PR #{pr_number}: {exc}")

    def _publish(self, task: Task, path: Path, summary: str) -> None:
        """Push the task branch and open its PR (once); later pushes update the same PR."""
        self.worktrees.push(path, task.id)
        state = self.state.get(task.id)
        if state.pr_number is not None:
            return
        branch = self.worktrees.branch_for(task.id)
        existing = self.github.find_open_pr(branch)
        if existing:
            self.state.update(task.id, pr_number=existing.number, pr_url=existing.url)
            self.log(f"[{task.id}] reusing PR #{existing.number}")
            return
        stacked = self._stack_target(task)
        if stacked:
            base, stacked_on, dependency_prs = stacked[0], stacked[0], [stacked[1].number]
        else:
            base, stacked_on = self.config.git.base_branch, None
            dependency_prs = [n for d in task.depends_on if (n := self.state.get(d).pr_number) is not None]
        pr = self.github.create_pr(
            branch=branch,
            base=base,
            title=task.title,
            body=pr_body(task, summary, state.issue_number, dependency_prs, stacked_on),
            cwd=path,
        )
        self.state.update(task.id, pr_number=pr.number, pr_url=pr.url)
        self.log(f"[{task.id}] PR #{pr.number} {pr.url}")

    def _stack_target(self, task: Task) -> tuple[str, Ref] | None:
        """Stack the PR on its dependency's branch when there is exactly one dependency whose PR
        is still open (into any branch, so chains stack too). Returns (branch, dependency PR)."""
        if len(task.depends_on) != 1:
            return None
        dependency_branch = self.worktrees.branch_for(task.depends_on[0])
        dependency_pr = self.github.find_open_pr(dependency_branch)
        if dependency_pr is None:
            return None  # already merged (or never published): nothing to stack on
        return dependency_branch, dependency_pr

    def _resumable(self, session_id: str | None) -> str | None:
        """The session to continue, or None when agent.resume_sessions is off."""
        return session_id if self.config.agent.resume_sessions else None

    def _add_cost(self, task_id: str, cost: float, usage: Usage | None = None) -> None:
        current = self.state.get(task_id)
        changes: dict = {"cost_usd": current.cost_usd + cost}
        if usage is not None:
            changes.update(
                input_tokens=current.input_tokens + usage.input_tokens,
                output_tokens=current.output_tokens + usage.output_tokens,
                cache_write_tokens=current.cache_write_tokens + usage.cache_write_tokens,
                cache_read_tokens=current.cache_read_tokens + usage.cache_read_tokens,
            )
        self.state.update(task_id, **changes)
        with self._spent_lock:
            self._run_spent += cost


def retry_note(error: str | None) -> str:
    reason = f" It failed with: {error.strip()[:500]}" if error else ""
    return (
        "This is a retry: a previous attempt at this task did not finish." + reason + " Work already "
        "committed on this branch is kept; uncommitted edits from that attempt were discarded.\n\n"
    )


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
