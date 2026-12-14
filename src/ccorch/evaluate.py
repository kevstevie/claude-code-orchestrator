"""Run benchmark trials under different conditions (`ccorch eval run`).

A trial copies a case's starting files into a new git repository, lets one condition work on it,
then grades the result with the case's hidden tests, which no agent ever saw. Conditions:

    baseline               one `claude -p` session gets the goal and every task at once
    harness                ccorch: one worktree and session per task, no verification, no review
    harness+verify         ... plus the verify loop, using the case's visible check
    harness+review         ... plus the automated review
    harness+verify+review  both
    <harness...>+fresh     fix rounds start new sessions (agent.resume_sessions = false)

Every condition uses the same [agent] settings (model, permissions, tools) from the config, the
same budget for a whole trial, and the same information: when a case has a visible check, every
condition is told the command. Each trial runs in a new scratch directory that holds nothing from
other trials, and the hidden tests exist on disk only while the check runs, in a directory that is
deleted at once. An agent with a shell can still search the whole machine (the benchmark folder
itself, or archived trials), so strict runs need a sandbox or no Bash tool.
"""

from __future__ import annotations

import json
import math
import shlex
import shutil
import tempfile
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
    passed: bool = False  # what is delivered without a human (for the harness: succeeded tasks only)
    passed_all_work: bool = False  # all committed work, including tasks that stopped for a human
    check_exit: int | None = None
    check_timed_out: bool = False
    merge_conflict: str | None = None  # the task whose branch did not merge into the delivered result
    tasks_total: int = 0
    tasks_succeeded: int = 0
    tasks_needs_human: int = 0
    tasks_failed: int = 0  # failed, skipped or never run
    cost_usd: float = 0.0
    wall_seconds: float = 0.0  # the agents' time only, not setup or grading
    claude_runs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    review_rounds: int = 0
    verify_rounds: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    error: str | None = None  # the agents failed (counts as a fair result)
    infra_error: str | None = None  # the evaluation itself broke: the trial says nothing about the condition
    started_at: str = ""
    model: str | None = None
    ccorch_version: str = __version__
    run_id: str = ""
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
    results_dir: Path  # where finished trials are archived (repository, logs, check output)
    runner: CommandRunner
    trial_budget_usd: float  # the same cap on one whole trial, for every condition
    log: Logger = print
    run_id: str = ""


def trial_path(settings: EvalSettings, case: BenchCase, condition: Condition, trial: int) -> Path:
    return settings.results_dir / case.id / condition.name / str(trial)


def preflight(cases: Iterable[BenchCase], conditions: Iterable[Condition], trials: int,
              settings: EvalSettings, out: Path) -> None:
    """Fail before any paid run when a trial could not work."""
    cases, conditions = list(cases), list(conditions)
    if not (settings.trial_budget_usd > 0 and math.isfinite(settings.trial_budget_usd)):
        raise ConfigError("the trial budget must be a positive number of dollars")
    names = [c.name for c in conditions]
    if len(set(names)) != len(names):
        raise ConfigError(f"a condition is listed twice: {', '.join(names)}")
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
    for case, condition, n in trial_schedule(cases, conditions, trials):
        if trial_path(settings, case, condition, n).exists():
            raise BenchError(f"{trial_path(settings, case, condition, n)} already exists; use a new results directory")
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a", encoding="utf-8"):
            pass
    except OSError as exc:
        raise BenchError(f"cannot append to {out}: {exc}") from exc


def run_trial(case: BenchCase, condition: Condition, trial: int, settings: EvalSettings) -> TrialResult:
    """Run one trial in a fresh scratch directory that holds nothing from other trials, grade it
    in a second directory that is deleted at once, then archive the trial under results_dir."""
    archive = trial_path(settings, case, condition, trial)
    result = TrialResult(
        case=case.id, condition=condition.name, trial=trial, model=settings.config.agent.model,
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), run_id=settings.run_id,
        trial_dir=str(archive),
    )
    scratch = Path(tempfile.mkdtemp(prefix="ccorch-trial-"))
    repo = scratch / "repo"
    started = None
    try:
        repo.mkdir()
        start = materialize(case, repo, settings.runner)
        started = time.monotonic()
        if condition.harness:
            states = _run_harness(case, condition, repo, scratch, settings, result)
        else:
            _run_baseline(case, repo, scratch, settings, result)
        result.wall_seconds = round(time.monotonic() - started, 1)
        started = None
        if condition.harness:
            _grade_harness(case, repo, scratch, start, states, settings, result)
        else:
            head = git(settings.runner, repo, "rev-parse", "HEAD")
            result.passed = result.passed_all_work = _grade(case, repo, scratch, start, head, settings, result)
    except Exception as exc:  # a broken trial is recorded, and the evaluation goes on
        result.infra_error = f"{type(exc).__name__}: {exc}"
        result.passed = result.passed_all_work = False
    finally:
        if started is not None:
            result.wall_seconds = round(time.monotonic() - started, 1)
        result.claude_runs = _count_claude_runs(scratch / "logs")
        if result.model is None:
            result.model = _model_from_logs(scratch / "logs")
        try:
            archive.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(scratch), str(archive))
        except OSError as exc:
            result.infra_error = result.infra_error or f"could not archive the trial: {exc}"
            shutil.rmtree(scratch, ignore_errors=True)
            result.trial_dir = ""
    return result


def _trial_config(case: BenchCase, condition: Condition, settings: EvalSettings) -> Config:
    config = settings.config
    budget = settings.trial_budget_usd
    per_run = budget if config.agent.max_budget_usd is None else min(budget, config.agent.max_budget_usd)
    return replace(
        config,
        state_dir=".ccorch",
        max_total_cost_usd=budget,
        agent=replace(config.agent, resume_sessions=condition.resume, max_budget_usd=per_run, isolated=True),
        git=replace(config.git, base_branch="main", worktree_dir=".ccorch/worktrees"),
        github=replace(config.github, enabled=False),
        review=replace(config.review, enabled=condition.review),
        verify=replace(
            config.verify,
            command=case.visible_check if condition.verify else (),
            timeout_seconds=case.timeout_seconds,
        ),
    )


def _run_harness(case, condition, repo: Path, scratch: Path, settings: EvalSettings, result: TrialResult) -> dict:
    config = _trial_config(case, condition, settings)
    plan = harness_plan(case)
    recorder = RunRecorder(scratch / "logs")
    agent = ClaudeAgent(config.agent, settings.runner, recorder=recorder)
    log_file = scratch / "run.log"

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
    try:
        orchestrator.run()
    finally:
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
    if result.tasks_succeeded < result.tasks_total:
        result.error = (f"{result.tasks_succeeded} of {result.tasks_total} task(s) succeeded"
                        f" ({result.tasks_needs_human} need a human)")
    return {"plan": plan, "states": states, "prefix": config.git.branch_prefix}


def _run_baseline(case, repo: Path, scratch: Path, settings: EvalSettings, result: TrialResult) -> None:
    config = settings.config
    tasks = max(1, len(case.plan.tasks))
    # one session does the work of every task, so it gets every task's time; the budget is the trial's
    agent_config = replace(config.agent, max_budget_usd=settings.trial_budget_usd,
                           timeout_seconds=config.agent.timeout_seconds * tasks, isolated=True)
    agent = ClaudeAgent(agent_config, settings.runner, recorder=RunRecorder(scratch / "logs"))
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
    # whatever the session left is committed and graded, even after an error
    git(settings.runner, repo, "add", "-A")
    if git(settings.runner, repo, "status", "--porcelain"):
        git(settings.runner, repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-verify",
            "-m", "baseline work")


def _grade_harness(case, repo: Path, scratch: Path, start: str, info: dict, settings: EvalSettings,
                   result: TrialResult) -> None:
    """Grade twice when they differ: the succeeded branches (what is delivered without a human),
    and every task branch with commits (the same rule as the baseline's: all committed work)."""
    plan, states, prefix = info["plan"], info["states"], info["prefix"]
    delivered, all_work = [], []
    for task in plan.topological_order():
        state = states.get(task.id)
        if state is None:
            continue
        branch = state.branch or f"{prefix}{task.id}"
        if not _has_commits(settings.runner, repo, start, branch):
            continue
        all_work.append((task.id, branch))
        if state.status == TaskStatus.SUCCEEDED:
            delivered.append((task.id, branch))
    head, conflict = _merge(repo, start, delivered, settings)
    if head is None:
        result.merge_conflict = conflict
        result.passed = False
    else:
        result.passed = _grade(case, repo, scratch, start, head, settings, result)
    if all_work == delivered:
        result.passed_all_work = result.passed
        return
    head_all, _ = _merge(repo, start, all_work, settings)
    result.passed_all_work = head_all is not None and _grade(case, repo, scratch, start, head_all, settings,
                                                             None, log_name="check-all-work.log")


def _has_commits(runner: CommandRunner, repo: Path, start: str, branch: str) -> bool:
    exists = runner.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=repo, timeout=60)
    if exists.returncode != 0:
        return False
    return git(runner, repo, "rev-list", "--count", f"{start}..{branch}") != "0"


def _merge(repo: Path, start: str, branches: list[tuple[str, str]], settings: EvalSettings) -> tuple[str | None, str | None]:
    """Merge the branches in order onto the start commit, in a temporary worktree. Returns the
    merged commit, or None and the task whose branch did not merge."""
    runner = settings.runner
    with tempfile.TemporaryDirectory(prefix="ccorch-merge-") as tmp:
        tree = Path(tmp) / "tree"
        git(runner, repo, "worktree", "add", "-q", "--detach", str(tree), start)
        try:
            for task_id, branch in branches:
                merged = runner.run(
                    ["git", "-c", "core.hooksPath=/dev/null", "merge", "-q", "--no-ff", "--no-edit", branch],
                    cwd=tree, timeout=120,
                )
                if merged.returncode != 0:
                    runner.run(["git", "merge", "--abort"], cwd=tree, timeout=120)
                    return None, task_id
            return git(runner, tree, "rev-parse", "HEAD"), None
        finally:
            runner.run(["git", "worktree", "remove", "--force", str(tree)], cwd=repo, timeout=120)
            runner.run(["git", "worktree", "prune"], cwd=repo, timeout=120)


def _grade(case: BenchCase, repo: Path, scratch: Path, start: str, head: str, settings: EvalSettings,
           result: TrialResult | None, log_name: str = "check.log") -> bool:
    """Check out `head` in a temporary directory, add the hidden tests and run the check. The
    directory is deleted at once, so the hidden tests never stay on disk where a later trial's
    agent could find them. Exit 126/127 (the check could not start) breaks the trial; a timeout counts as a failure."""
    runner = settings.runner
    with tempfile.TemporaryDirectory(prefix="ccorch-grade-") as tmp:
        grade = Path(tmp) / "grade"
        git(runner, repo, "worktree", "add", "-q", "--detach", str(grade), head)
        try:
            if result is not None:
                for line in git(runner, grade, "diff", "--numstat", start, head).splitlines():
                    added, removed, _ = line.split("\t", 2)
                    if added.isdigit() and removed.isdigit():  # binary files show "-"
                        result.lines_added += int(added)
                        result.lines_removed += int(removed)
            overlay(case.hidden_dir, grade)  # the hidden tests arrive only now, after every agent has finished
            checked = run_command(case, case.check, grade, runner)
        finally:
            runner.run(["git", "worktree", "remove", "--force", str(grade)], cwd=repo, timeout=120)
            runner.run(["git", "worktree", "prune"], cwd=repo, timeout=120)
    (scratch / log_name).write_text(checked.stdout + "\n--- stderr ---\n" + checked.stderr, encoding="utf-8")
    if result is not None:
        result.check_exit = checked.returncode
        result.check_timed_out = checked.timed_out
    if checked.returncode in (126, 127):
        raise BenchError(f"the hidden check could not start (exit {checked.returncode}); see {log_name}")
    return checked.returncode == 0 and not checked.timed_out


def _count_claude_runs(logs: Path) -> int:
    if not logs.is_dir():
        return 0
    return sum(1 for p in logs.glob("*/*.json") if not p.name.endswith("-verify.json"))


def _model_from_logs(logs: Path) -> str | None:
    """The model the runs used, from the CLI's own output, when the config names none."""
    if not logs.is_dir():
        return None
    for path in sorted(logs.glob("*/*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8")).get("raw") or {}
        except (OSError, ValueError, AttributeError):
            continue
        models = raw.get("modelUsage") if isinstance(raw, dict) else None
        if isinstance(models, dict) and models:
            return ",".join(sorted(models))
    return None


def trial_schedule(cases: list[BenchCase], conditions: list[Condition], trials: int) -> list[tuple[BenchCase, Condition, int]]:
    """Case by case, trial by trial, every condition in turn, so slow drift (load, rate limits)
    affects every condition alike. The order of conditions rotates with each trial, so no
    condition always runs first (and finds a colder prompt cache than the others)."""
    schedule = []
    for case in cases:
        for n in range(1, trials + 1):
            shift = (n - 1) % len(conditions) if conditions else 0
            for cond in conditions[shift:] + conditions[:shift]:
                schedule.append((case, cond, n))
    return schedule


def run_eval(
    cases: list[BenchCase], conditions: list[Condition], trials: int, settings: EvalSettings, out: Path
) -> list[TrialResult]:
    preflight(cases, conditions, trials, settings, out)
    schedule = trial_schedule(cases, conditions, trials)
    results = []
    for index, (case, condition, n) in enumerate(schedule, 1):
        settings.log(f"[{index}/{len(schedule)}] {case.id} / {condition.name} / trial {n}")
        result = run_trial(case, condition, n, settings)
        results.append(result)
        with out.open("a", encoding="utf-8") as fh:  # written as it goes, so an interrupted eval keeps its trials
            fh.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
        verdict = "passed" if result.passed else "failed"
        detail = f", error: {result.error}" if result.error else ""
        if result.infra_error:
            verdict, detail = "BROKEN", f", {result.infra_error}"
        settings.log(f"    {verdict}, ${result.cost_usd:.2f}, {result.wall_seconds:.0f}s{detail}")
    return results
