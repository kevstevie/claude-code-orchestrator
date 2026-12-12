"""Run benchmark trials under different conditions (`ccorch eval run`).

A trial copies a case's starting files into a new git repository, lets one condition work on it,
then grades the result with the case's hidden tests, which no agent ever saw. Conditions:

    baseline               one `claude -p` session gets the goal and every task at once
    harness                ccorch: one worktree and session per task, no verification, no review
    harness+verify         ... plus the verify loop, using the case's visible check
    harness+review         ... plus the automated review
    harness+verify+review  both
    <harness...>+fresh     fix rounds start new sessions (agent.resume_sessions = false)

Every condition uses the same [agent] settings (model, permissions, tools) from the config, and
the same information: when a case has a visible check, every condition is told the command.
"""

from __future__ import annotations

import json
import shlex
import shutil
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import __version__
from .agent import ClaudeAgent, Usage
from .bench import BenchCase, BenchError, git, materialize, overlay, run_command
from .config import Config, ConfigError
from .orchestrator import Orchestrator, state_path
from .proc import CommandRunner
from .review import Reviewer
from .runlog import RunRecorder
from .state import StateStore, TaskStatus
from .tasks import Plan
from .verify import Verifier
from .worktree import WorktreeManager

Logger = Callable[[str], None]

BASELINE_SYSTEM_PROMPT = (
    "You are working alone on a whole project in the current directory, which is a git "
    "repository. Do not run git commit, git push or create pull requests: your changes are "
    "committed for you when you finish. Complete every task, add or update tests, and run them "
    "before you finish. End with a short summary of what you changed and how you verified it."
)

HARNESS_BASES = ("harness", "harness+verify", "harness+review", "harness+verify+review")
CONDITION_NAMES = ("baseline",) + HARNESS_BASES + tuple(f"{b}+fresh" for b in HARNESS_BASES)


@dataclass(frozen=True)
class Condition:
    name: str
    harness: bool
    verify: bool = False
    review: bool = False
    resume: bool = True


def parse_condition(name: str) -> Condition:
    name = name.strip()
    if name not in CONDITION_NAMES:
        raise ConfigError(f"unknown condition {name!r}; choose from: {', '.join(CONDITION_NAMES)}")
    if name == "baseline":
        return Condition(name, harness=False)
    parts = set(name.split("+")[1:])
    return Condition(name, harness=True, verify="verify" in parts, review="review" in parts,
                     resume="fresh" not in parts)


def check_hint(case: BenchCase) -> str:
    if not case.visible_check:
        return ""
    return f"You can check your work by running `{shlex.join(case.visible_check)}`."


def harness_plan(case: BenchCase) -> Plan:
    """The case's plan, with the visible check command added to every task's prompt."""
    hint = check_hint(case)
    if not hint:
        return case.plan
    data = case.plan.to_dict()
    for task in data["tasks"]:
        task["prompt"] = f"{task['prompt'].rstrip()}\n\n{hint}"
    return Plan.from_dict(data)


def baseline_prompt(case: BenchCase) -> str:
    plan = case.plan
    lines = []
    if plan.goal:
        lines += [f"Overall project goal: {plan.goal}", ""]
    lines += ["Complete all of the following tasks, in an order that respects their dependencies.", ""]
    for task in plan.topological_order():
        lines += [f"## Task {task.id}: {task.title}", "", task.prompt.rstrip()]
        if task.depends_on:
            lines += ["", f"Depends on: {', '.join(task.depends_on)}"]
        if task.acceptance:
            lines += ["", "Acceptance criteria:"] + [f"- {a}" for a in task.acceptance]
        lines.append("")
    hint = check_hint(case)
    if hint:
        lines.append(hint)
    return "\n".join(lines).rstrip() + "\n"


@dataclass
class TrialResult:
    case: str
    condition: str
    trial: int
    passed: bool = False
    check_exit: int | None = None
    check_timed_out: bool = False
    merge_conflict: str | None = None  # the task whose branch did not merge
    tasks_total: int = 0
    tasks_succeeded: int = 0
    tasks_needs_human: int = 0
    tasks_failed: int = 0  # failed, skipped or never run
    cost_usd: float = 0.0
    wall_seconds: float = 0.0
    claude_runs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    review_rounds: int = 0
    verify_rounds: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    error: str | None = None
    started_at: str = ""
    model: str | None = None
    ccorch_version: str = __version__
    trial_dir: str = ""

    @property
    def usage(self) -> Usage:
        return Usage(self.input_tokens, self.output_tokens, self.cache_write_tokens, self.cache_read_tokens)

    def add_usage(self, usage: Usage) -> None:
        total = self.usage + usage
        self.input_tokens, self.output_tokens = total.input_tokens, total.output_tokens
        self.cache_write_tokens, self.cache_read_tokens = total.cache_write_tokens, total.cache_read_tokens

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        ratio = self.usage.cache_hit_ratio
        data["cache_hit_ratio"] = None if ratio is None else round(ratio, 4)
        return data


@dataclass
class EvalSettings:
    config: Config
    workdir: Path
    runner: CommandRunner
    trial_budget_usd: float | None = None  # the same cap for every condition's whole trial
    log: Logger = print


def preflight(cases: Iterable[BenchCase], conditions: Iterable[Condition], settings: EvalSettings) -> None:
    """Fail before any paid run when a trial could not work."""
    cases, conditions = list(cases), list(conditions)
    for condition in conditions:
        if condition.verify:
            missing = [c.id for c in cases if not c.visible_check]
            if missing:
                raise ConfigError(
                    f"{condition.name} uses the case's visible_check, which these cases lack: {', '.join(missing)}"
                )
    program = settings.config.agent.command[0]
    if "/" not in program and shutil.which(program) is None:
        raise ConfigError(f"agent.command: {program!r} was not found on PATH")
    for case in cases:
        if case.visible_check and any(c.verify for c in conditions):
            Verifier(replace(settings.config.verify, command=case.visible_check), settings.runner, None).check_available()


def run_trial(case: BenchCase, condition: Condition, trial: int, settings: EvalSettings) -> TrialResult:
    trial_dir = settings.workdir / case.id / condition.name / str(trial)
    result = TrialResult(
        case=case.id, condition=condition.name, trial=trial, model=settings.config.agent.model,
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), trial_dir=str(trial_dir),
    )
    try:
        trial_dir.mkdir(parents=True)
        repo = trial_dir / "repo"
        repo.mkdir()
        start = materialize(case, repo, settings.runner)
        started = time.monotonic()
        if condition.harness:
            graded_head = _run_harness(case, condition, repo, trial_dir, settings, result)
        else:
            graded_head = _run_baseline(case, repo, trial_dir, settings, result)
        result.wall_seconds = round(time.monotonic() - started, 1)
        result.claude_runs = _count_claude_runs(trial_dir / "logs")
        if graded_head is not None:
            _grade(case, repo, trial_dir / "grade", start, graded_head, settings, result)
    except Exception as exc:  # a broken trial is recorded, and the evaluation goes on
        result.error = f"{type(exc).__name__}: {exc}"
        result.passed = False
    return result


def _trial_config(case: BenchCase, condition: Condition, settings: EvalSettings) -> Config:
    config = settings.config
    return replace(
        config,
        state_dir=".ccorch",
        max_total_cost_usd=settings.trial_budget_usd or config.max_total_cost_usd,
        agent=replace(config.agent, resume_sessions=condition.resume),
        git=replace(config.git, base_branch="main", worktree_dir=".ccorch/worktrees"),
        github=replace(config.github, enabled=False),
        review=replace(config.review, enabled=condition.review),
        verify=replace(
            config.verify,
            command=case.visible_check if condition.verify else (),
            timeout_seconds=case.timeout_seconds,
        ),
    )


def _run_harness(case, condition, repo: Path, trial_dir: Path, settings: EvalSettings, result: TrialResult) -> str | None:
    config = _trial_config(case, condition, settings)
    plan = harness_plan(case)
    recorder = RunRecorder(trial_dir / "logs")
    agent = ClaudeAgent(config.agent, settings.runner, recorder=recorder)
    log_file = trial_dir / "run.log"

    def log(message: str) -> None:
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(message + "\n")

    orchestrator = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=agent,
        worktrees=WorktreeManager(repo, config.git, settings.runner),
        reviewer=Reviewer(config.review, agent) if config.review.enabled else None,
        verifier=Verifier(config.verify, settings.runner, recorder) if config.verify.command else None,
        log=log,
    )
    orchestrator.run()
    states = {s.id: s for s in orchestrator.state.all()}
    result.tasks_total = len(plan.tasks)
    for task_id in plan.ids:
        state = states.get(task_id)
        if state is None:
            result.tasks_failed += 1
            continue
        result.cost_usd += state.cost_usd
        result.add_usage(Usage(state.input_tokens, state.output_tokens, state.cache_write_tokens, state.cache_read_tokens))
        result.review_rounds += state.review_rounds
        result.verify_rounds += state.verify_rounds
        if state.status == TaskStatus.SUCCEEDED:
            result.tasks_succeeded += 1
        elif state.status == TaskStatus.NEEDS_HUMAN:
            result.tasks_needs_human += 1
        else:
            result.tasks_failed += 1
    result.cost_usd = round(result.cost_usd, 6)

    # what the harness delivers without a human: the succeeded task branches, merged in order
    grade = trial_dir / "grade"
    head = git(settings.runner, repo, "rev-parse", "main")
    git(settings.runner, repo, "worktree", "add", "-q", "--detach", str(grade), head)
    for task in plan.topological_order():
        state = states.get(task.id)
        if state is None or state.status != TaskStatus.SUCCEEDED:
            continue
        branch = state.branch or f"{config.git.branch_prefix}{task.id}"
        merged = settings.runner.run(
            ["git", "-c", "core.hooksPath=/dev/null", "merge", "-q", "--no-ff", "--no-edit", branch],
            cwd=grade, timeout=120,
        )
        if merged.returncode != 0:
            settings.runner.run(["git", "merge", "--abort"], cwd=grade, timeout=120)
            result.merge_conflict = task.id
            return None
    return git(settings.runner, grade, "rev-parse", "HEAD")


def _run_baseline(case, repo: Path, trial_dir: Path, settings: EvalSettings, result: TrialResult) -> str | None:
    config = settings.config
    agent_config = replace(config.agent, max_budget_usd=settings.trial_budget_usd or config.agent.max_budget_usd)
    agent = ClaudeAgent(agent_config, settings.runner, recorder=RunRecorder(trial_dir / "logs"))
    run = agent.run(
        baseline_prompt(case),
        cwd=repo,
        label=("baseline", "worker"),
        append_system_prompt=BASELINE_SYSTEM_PROMPT,
    )
    result.cost_usd = round(run.cost_usd, 6)
    result.add_usage(run.usage)
    result.tasks_total = len(case.plan.tasks)
    if not run.ok:
        result.error = f"the baseline run failed: {run.error}"
    # whatever the session left is graded, even after an error, as the harness's committed work is
    git(settings.runner, repo, "add", "-A")
    if git(settings.runner, repo, "status", "--porcelain"):
        git(settings.runner, repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-verify",
            "-m", "baseline work")
    head = git(settings.runner, repo, "rev-parse", "HEAD")
    git(settings.runner, repo, "worktree", "add", "-q", "--detach", str(trial_dir / "grade"), head)
    return head


def _grade(case: BenchCase, repo: Path, grade: Path, start: str, head: str, settings: EvalSettings,
           result: TrialResult) -> None:
    numstat = git(settings.runner, grade, "diff", "--numstat", start, head)
    for line in numstat.splitlines():
        added, removed, _ = line.split("\t", 2)
        if added.isdigit() and removed.isdigit():  # binary files show "-"
            result.lines_added += int(added)
            result.lines_removed += int(removed)
    overlay(case.hidden_dir, grade)  # the hidden tests arrive only now, after every agent has finished
    checked = run_command(case, case.check, grade, settings.runner)
    result.check_exit = checked.returncode
    result.check_timed_out = checked.timed_out
    result.passed = checked.returncode == 0 and not checked.timed_out
    (grade.parent / "check.log").write_text(checked.stdout + "\n--- stderr ---\n" + checked.stderr, encoding="utf-8")


def _count_claude_runs(logs: Path) -> int:
    if not logs.is_dir():
        return 0
    return sum(1 for p in logs.glob("*/*.json") if not p.name.endswith("-verify.json"))


def trial_schedule(cases: list[BenchCase], conditions: list[Condition], trials: int) -> list[tuple[BenchCase, Condition, int]]:
    """Case by case, trial by trial, every condition in turn, so slow drift (load, rate limits)
    affects every condition alike."""
    return [(case, cond, n) for case in cases for n in range(1, trials + 1) for cond in conditions]


def run_eval(
    cases: list[BenchCase], conditions: list[Condition], trials: int, settings: EvalSettings, out: Path
) -> list[TrialResult]:
    preflight(cases, conditions, settings)
    schedule = trial_schedule(cases, conditions, trials)
    results = []
    for index, (case, condition, n) in enumerate(schedule, 1):
        trial_dir = settings.workdir / case.id / condition.name / str(n)
        if trial_dir.exists():
            raise BenchError(f"{trial_dir} already exists; use a new --workdir")
        settings.log(f"[{index}/{len(schedule)}] {case.id} / {condition.name} / trial {n}")
        result = run_trial(case, condition, n, settings)
        results.append(result)
        with out.open("a", encoding="utf-8") as fh:  # written as it goes, so an interrupted eval keeps its trials
            fh.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
        verdict = "passed" if result.passed else "failed"
        detail = f", error: {result.error}" if result.error else ""
        settings.log(f"    {verdict}, ${result.cost_usd:.2f}, {result.wall_seconds:.0f}s{detail}")
    return results
