"""Command-line entry point: `ccorch`."""

from __future__ import annotations

import argparse
import json
import math
import shlex
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from . import __version__
from .agent import ClaudeAgent, Usage
from .bench import BenchCase, BenchError, CaseCheck, check_case, load_bench
from .evalreport import ResultsError, build_report, load_results, render_markdown
from .evaluate import CONDITION_NAMES, EvalSettings, parse_condition, run_eval, trial_schedule
from .config import DEFAULT_CONFIG_NAME, EXAMPLE_CONFIG, Config, ConfigError, load_config
from .github import GitHubClient, GitHubError
from .orchestrator import Orchestrator, state_path
from .planner import Planner, PlannerOutputError
from .proc import CommandRunner, SubprocessRunner
from .review import Reviewer
from .runlog import RunRecorder
from .verify import Verifier
from .state import StateError, StateStore, TaskState, TaskStatus, run_lock
from .tasks import Plan, PlanError, load_plan, save_plan
from .worktree import WorktreeError, WorktreeManager


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ccorch",
        description="Orchestrate headless Claude Code agents across git worktrees, issues and PRs.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c", "--config", default=None, help=f"config file (default: ./{DEFAULT_CONFIG_NAME} if present)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write an example orchestrator.toml")
    init.add_argument("--force", action="store_true", help="overwrite an existing file")
    init.set_defaults(func=cmd_init)

    check = sub.add_parser("check-config", help="validate the config file and print it")
    check.set_defaults(func=cmd_check_config)

    show = sub.add_parser("show", help="validate a plan and print its execution order")
    show.add_argument("plan", help="plan file (.toml or .json)")
    show.set_defaults(func=cmd_show)

    plan = sub.add_parser("plan", help="ask Claude Code to split a goal into a task plan")
    plan.add_argument("goal", help="what you want built, in plain words")
    plan.add_argument("-o", "--output", default="plan.json", help="where to write the plan (default: plan.json)")
    plan.add_argument("--max-tasks", type=positive_int, help="most tasks to plan (default: planner.max_tasks)")
    plan.add_argument("--force", action="store_true", help="overwrite an existing plan file")
    plan.set_defaults(func=cmd_plan)

    run = sub.add_parser("run", help="run the plan's tasks with Claude Code agents")
    run.add_argument("plan", help="plan file (.toml or .json)")
    run.add_argument(
        "--only",
        nargs="+",
        metavar="TASK",
        help="limit the run to these task ids (failed and needs_human ones are retried; "
        "succeeded ones are not rerun, see `ccorch reset`)",
    )
    run.add_argument("--dry-run", action="store_true", help="print what would run and exit")
    run.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="show the state of the last run")
    status.set_defaults(func=cmd_status)

    reset = sub.add_parser("reset", help="mark tasks as pending so the next run does them again")
    reset.add_argument("tasks", nargs="+", metavar="TASK")
    reset.set_defaults(func=cmd_reset)

    clean = sub.add_parser(
        "clean", help="remove task worktrees (branches and commits are kept; git-ignored files are deleted)"
    )
    clean.add_argument("tasks", nargs="*", metavar="TASK",
                       help="only these tasks (default: every task in the state; unfinished ones need --all)")
    clean.add_argument("--all", action="store_true",
                       help="also remove worktrees of tasks that did not succeed (failed, needs human, pending, ...)")
    clean.add_argument("--force", action="store_true", help="also remove worktrees with uncommitted changes")
    clean.add_argument("--dry-run", action="store_true", help="only print what would be removed")
    clean.set_defaults(func=cmd_clean)

    evaluate = sub.add_parser("eval", help="measure the harness against a benchmark of cases with hidden tests")
    eval_sub = evaluate.add_subparsers(dest="eval_command", required=True)
    check = eval_sub.add_parser(
        "check", help="check benchmark cases without claude: the hidden check fails at the start "
                      "and passes with the reference solution"
    )
    check.add_argument("bench", help="a case directory, or a directory of cases")
    check.add_argument("--keep", metavar="DIR", help="build the checkouts in DIR and keep them (default: a temp dir)")
    check.set_defaults(func=cmd_eval_check)
    erun = eval_sub.add_parser(
        "run", help="run benchmark trials under each condition and append the results as JSON lines "
                    "(uses real claude runs, which cost money)"
    )
    erun.add_argument("bench", help="a case directory, or a directory of cases")
    erun.add_argument("--conditions", default="baseline,harness+verify+review",
                      help=f"comma-separated, from: {', '.join(CONDITION_NAMES)} (default: %(default)s)")
    erun.add_argument("--trials", type=positive_int, default=3, help="trials per case and condition (default: 3)")
    erun.add_argument("--cases", help="comma-separated case ids (default: every case)")
    erun.add_argument("--out", default="eval-results.jsonl", help="results file, appended to (default: %(default)s)")
    erun.add_argument("--results-dir", help="where finished trials are archived (default: the --out path "
                                            "without its suffix, plus -trials); trials run in temp dirs")
    erun.add_argument("--trial-budget-usd", type=float,
                      help="required: the dollar cap for one whole trial, the same for every condition "
                           "(max_total_cost_usd for the harness, --max-budget-usd for the baseline's single run)")
    erun.add_argument("--dry-run", action="store_true", help="only list the trials")
    erun.set_defaults(func=cmd_eval_run)
    ereport = eval_sub.add_parser(
        "report", help="summarize eval run results: pass rate, cost, time, cache hits, and each condition "
                       "against the baseline with 95%% bootstrap intervals"
    )
    ereport.add_argument("results", nargs="+", help="JSON lines files written by `ccorch eval run`")
    ereport.add_argument("--baseline", default="baseline", help="the condition to compare with (default: %(default)s)")
    ereport.add_argument("--run-id", help="only the rows of this run")
    ereport.add_argument("--json", action="store_true", help="print the report as JSON instead of Markdown")
    ereport.set_defaults(func=cmd_eval_report)
    return parser


def cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.config or DEFAULT_CONFIG_NAME)
    if path.exists() and not args.force:
        print(f"{path} already exists (use --force to overwrite)", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    print(f"wrote {path}")
    return 0


def cmd_check_config(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    print(config)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    plan = load_plan(args.plan)
    if plan.goal:
        print(f"goal: {plan.goal}")
    for index, task in enumerate(plan.topological_order(), start=1):
        deps = f"  (after: {', '.join(task.depends_on)})" if task.depends_on else ""
        print(f"{index:>2}. {task.id}: {task.title}{deps}")
    return 0


def repo_root(runner: CommandRunner) -> Path:
    result = runner.run(["git", "rev-parse", "--show-toplevel"])
    if not result.ok:
        raise WorktreeError("ccorch must run inside a git repository")
    return Path(result.stdout.strip())


def logs_path(root: Path, config: Config) -> Path:
    return root / config.state_dir / "logs"


def build_orchestrator(
    config: Config, plan: Plan, runner: CommandRunner | None = None, root: Path | None = None
) -> Orchestrator:
    runner = runner or SubprocessRunner()
    root = root or repo_root(runner)
    recorder = RunRecorder(logs_path(root, config))
    verifier = Verifier(config.verify, runner, recorder) if config.verify.command else None
    if verifier is not None:
        verifier.check_available()  # before any paid agent run
    agent = ClaudeAgent(config.agent, runner, recorder=recorder)
    return Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(root, config)),
        agent=agent,
        worktrees=WorktreeManager(root, config.git, runner),
        github=GitHubClient(config.github, runner, cwd=root) if config.github.enabled else None,
        reviewer=Reviewer(config.review, agent) if config.review.enabled else None,
        verifier=verifier,
    )


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive whole number (got {text!r})")
    return value


def cmd_plan(args: argparse.Namespace) -> int:
    output = Path(args.output)
    # check everything we can before the paid planner run
    if output.suffix.lower() != ".json":
        print(f"{output}: the plan is written as JSON, so the file name must end in .json", file=sys.stderr)
        return 1
    if output.exists() and not args.force:
        print(f"{output} already exists (use --force to overwrite)", file=sys.stderr)
        return 1
    if not output.parent.exists():
        print(f"{output.parent} does not exist", file=sys.stderr)
        return 1
    config = load_config(args.config)
    runner = SubprocessRunner()
    root = repo_root(runner)
    max_tasks = args.max_tasks or config.planner.max_tasks
    agent = ClaudeAgent(config.agent, runner, recorder=RunRecorder(logs_path(root, config)))
    planner = Planner(agent, allowed_tools=config.planner.allowed_tools)
    try:
        plan, cost = planner.plan(args.goal, cwd=root, max_tasks=max_tasks)
    except PlannerOutputError as exc:
        raw = root / config.state_dir / "planner-output.txt"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_text(exc.raw, encoding="utf-8")
        print(f"error: {exc} (the planner's answer is saved in {raw})", file=sys.stderr)
        return 2
    save_plan(plan, output)
    print(f"wrote {output} with {len(plan.tasks)} task(s) (cost ${cost:.2f}); review it, then: ccorch run {output}")
    for task in plan.topological_order():
        deps = f"  (after: {', '.join(task.depends_on)})" if task.depends_on else ""
        print(f"  - {task.id}: {task.title}{deps}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    plan = load_plan(args.plan)
    if args.dry_run:
        unknown = [t for t in (args.only or []) if t not in plan.ids]
        if unknown:
            print(f"error: unknown task id(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        chosen = [t for t in plan.topological_order() if not args.only or t.id in args.only]
        print(f"would run {len(chosen)} task(s) with max_parallel={config.max_parallel}:")
        for task in chosen:
            print(f"  - {task.id}: {task.title}")
        return 0
    orchestrator = build_orchestrator(config, plan)
    try:
        summary = orchestrator.run(only=args.only)
    except KeyError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 2
    print(
        f"succeeded: {len(summary.succeeded)}  failed: {len(summary.failed)}  "
        f"skipped: {len(summary.skipped)}  needs human: {len(summary.needs_human)}  "
        f"cost: ${summary.cost_usd:.2f} (this run: ${summary.run_cost_usd:.2f})"
    )
    if summary.budget_reached and summary.not_run:
        print(f"budget reached: max_total_cost_usd = {config.max_total_cost_usd:.2f}; "
              f"not finished: {', '.join(summary.not_run)}. Run `ccorch run` again to continue with a new budget.")
    elif summary.budget_reached:
        print(f"budget reached: max_total_cost_usd = {config.max_total_cost_usd:.2f}, but every task had finished.")
    return 0 if summary.ok else 1


def cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    root = repo_root(SubprocessRunner())
    path = state_path(root, config)
    if not path.exists():
        print("no runs yet")
        return 0
    states = StateStore(path).all()
    if not states:
        print("no runs yet")
        return 0
    width = max(len(s.id) for s in states)
    for s in states:
        extra = []
        if s.pr_url:
            extra.append(s.pr_url)
        if s.verify_passed is not None:
            rounds = f", {s.verify_rounds} fix" if s.verify_rounds else ""
            extra.append(f"verify {'ok' if s.verify_passed else 'failed'}{rounds}")
        cache = format_cache(task_usage(s))
        if cache:
            extra.append(cache)
        if s.error:
            extra.append(s.error.splitlines()[0][:100])
        print(f"{s.id:<{width}}  {s.status.value:<11}  ${s.cost_usd:>6.2f}  {'  '.join(extra)}")
    total = sum((task_usage(s) for s in states), Usage())
    line = f"\ntotal: ${sum(s.cost_usd for s in states):.2f}"
    if total.total_input_tokens or total.output_tokens:  # state from before tokens were recorded has none
        line += f", {format_tokens(total)}"
    print(line)
    logs = logs_path(root, config)
    if logs.is_dir():
        print(f"\nrun logs: {logs}/<task>/")
    return 0


def task_usage(state: TaskState) -> Usage:
    return Usage(state.input_tokens, state.output_tokens, state.cache_write_tokens, state.cache_read_tokens)


def format_cache(usage: Usage) -> str:
    ratio = usage.cache_hit_ratio
    return "" if ratio is None else f"cache {ratio:.0%}"


def format_tokens(usage: Usage) -> str:
    """e.g. "input 120,400 tokens (cache read 80%, cache write 12,000), output 3,100"."""
    parts = [f"input {usage.total_input_tokens:,} tokens"]
    ratio = usage.cache_hit_ratio
    if ratio is not None:
        parts[0] += f" (cache read {ratio:.0%}, cache write {usage.cache_write_tokens:,})"
    parts.append(f"output {usage.output_tokens:,}")
    return ", ".join(parts)


def cmd_reset(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    store = StateStore(state_path(repo_root(SubprocessRunner()), config))
    known = {s.id for s in store.all()}
    unknown = [t for t in args.tasks if t not in known]
    if unknown:
        print(f"error: no state for task(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    for task_id in args.tasks:
        # forget the commit so the next run starts the agent again (committed work stays on the branch)
        store.update(task_id, status=TaskStatus.PENDING, error=None, commit=None)
        print(f"{task_id}: pending")
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    runner = SubprocessRunner()
    root = repo_root(runner)
    path = state_path(root, config)
    if not path.exists():
        print("no runs yet")
        return 0
    worktrees = WorktreeManager(root, config.git, runner)
    counts = {"removed": 0, "kept": 0, "failed": 0}
    # a running `ccorch run` holds the lock; never pull a worktree out from under an agent,
    # and read the state only once we hold it so a finishing run cannot be overwritten
    with run_lock(path.parent):
        store = StateStore(path)
        states = {s.id: s for s in store.all()}
        unknown = [t for t in args.tasks if t not in states]
        if unknown:
            print(f"error: no state for task(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        chosen = [states[t] for t in args.tasks] if args.tasks else list(states.values())
        for s in chosen:
            try:
                outcome = _clean_one(s, worktrees, store, root, args)
            except WorktreeError as exc:
                print(f"failed {s.id}: {exc}", file=sys.stderr)
                outcome = "failed"
            if outcome:
                counts[outcome] += 1
    verb = "would remove" if args.dry_run else "removed"
    print(f"{verb} {counts['removed']} worktree(s), kept {counts['kept']}, failed {counts['failed']}; "
          "branches are unchanged")
    return 1 if counts["failed"] else 0


def _clean_one(s, worktrees: WorktreeManager, store: StateStore, root: Path, args: argparse.Namespace) -> str | None:
    """Remove one task's worktree if allowed. Returns removed, kept or None (nothing there)."""
    tree = worktrees.path_for(s.id)
    label = f"{s.id} ({tree.relative_to(root) if tree.is_relative_to(root) else tree})"
    if not tree.exists():
        if s.worktree and not args.dry_run:
            worktrees.prune()  # deleted by hand: forget git's record of it too
            store.update(s.id, worktree=None)
            print(f"{s.id}: worktree already gone")
        return None
    if s.status != TaskStatus.SUCCEEDED and not args.all:
        print(f"kept {label}: {s.status.value} (use --all)")
        return "kept"
    blocker = worktrees.removal_blocker(s.id)
    if blocker:  # even --force cannot make this safe
        print(f"kept {label}: {blocker}")
        return "kept"
    if worktrees.has_changes(tree) and not args.force:
        print(f"kept {label}: uncommitted changes (use --force to remove them)")
        return "kept"
    ignored = worktrees.ignored_files(s.id)
    also = ""
    if ignored:
        shown = ", ".join(ignored[:5]) + (f" and {len(ignored) - 5} more" if len(ignored) > 5 else "")
        also = f"; git-ignored files go with it: {shown}"
    if args.dry_run:
        print(f"would remove {label}{also}")
        return "removed"
    worktrees.remove(s.id, force=args.force)
    store.update(s.id, worktree=None)
    print(f"removed {label}{also}")
    return "removed"


def cmd_eval_check(args: argparse.Namespace) -> int:
    runner = SubprocessRunner()
    try:
        cases = load_bench(args.bench)
    except BenchError as exc:
        print(f"bench error: {exc}", file=sys.stderr)
        return 2
    if args.keep:
        workdir = Path(args.keep)
        if workdir.exists() and (not workdir.is_dir() or any(workdir.iterdir())):
            print(f"{workdir} is not an empty directory; pick a new one for --keep", file=sys.stderr)
            return 2
        workdir.mkdir(parents=True, exist_ok=True)
        return _check_cases(cases, workdir, runner)
    with tempfile.TemporaryDirectory(prefix="ccorch-eval-check-") as tmp:
        return _check_cases(cases, Path(tmp), runner)


def _check_cases(cases: list[BenchCase], workdir: Path, runner: CommandRunner) -> int:
    counts = {"ok": 0, "unverified": 0, "NOT OK": 0}
    for case in cases:
        try:
            report = check_case(case, workdir, runner)
        except (BenchError, OSError, shutil.Error) as exc:
            report = CaseCheck(case.id, problems=[str(exc)])
        counts[report.status] += 1
        print(f"{case.id}: {report.status}")
        for line in report.problems:
            print(f"  problem: {line}")
        for line in report.warnings:
            print(f"  warning: {line}")
        for line in report.notes:
            print(f"  {line}")
    print(f"\n{counts['ok']} ok, {counts['unverified']} unverified (no solution), {counts['NOT OK']} not ok")
    return 1 if counts["NOT OK"] else 0


def cmd_eval_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    try:
        cases = load_bench(args.bench)
    except BenchError as exc:
        print(f"bench error: {exc}", file=sys.stderr)
        return 2
    if args.cases:
        wanted = [c.strip() for c in args.cases.split(",") if c.strip()]
        unknown = sorted(set(wanted) - {c.id for c in cases})
        if unknown:
            print(f"unknown case(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        cases = [c for c in cases if c.id in wanted]
    names = [n.strip() for n in args.conditions.split(",") if n.strip()]
    conditions = [parse_condition(n) for n in dict.fromkeys(names)]
    if not conditions:
        print("no conditions given", file=sys.stderr)
        return 2
    budget = args.trial_budget_usd
    if budget is not None and not (math.isfinite(budget) and budget > 0):
        print("--trial-budget-usd must be a positive number", file=sys.stderr)
        return 2
    schedule = trial_schedule(cases, conditions, args.trials)
    print(f"{len(schedule)} trial(s): {len(cases)} case(s) x {len(conditions)} condition(s) x {args.trials}")
    if args.dry_run:
        for case, condition, n in schedule:
            print(f"  {case.id} / {condition.name} / trial {n}")
        return 0
    if budget is None:
        print("--trial-budget-usd is required, so every condition gets the same cap", file=sys.stderr)
        return 2
    out = Path(args.out)
    results_dir = (Path(args.results_dir) if args.results_dir else out.with_name(out.stem + "-trials")).resolve()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:6]
    settings = EvalSettings(config=config, results_dir=results_dir, runner=SubprocessRunner(),
                            trial_budget_usd=budget, run_id=run_id)
    print(f"run {run_id}; trials are archived in {results_dir}")
    try:
        results = run_eval(cases, conditions, args.trials, settings, out)
    except BenchError as exc:
        print(f"bench error: {exc}", file=sys.stderr)
        return 2
    passed = sum(r.passed for r in results)
    broken = sum(1 for r in results if r.infra_error)
    print(f"\n{passed} of {len(results)} trial(s) passed; results appended to {out}")
    print(f"summarize with: ccorch eval report {shlex.quote(str(out))} --run-id {run_id}")
    if broken:
        print(f"{broken} trial(s) broke for reasons outside the agents (infra_error); "
              "they say nothing about the conditions", file=sys.stderr)
        return 1
    return 0


def cmd_eval_report(args: argparse.Namespace) -> int:
    try:
        notes: list[str] = []
        rows = load_results(args.results, run_id=args.run_id, warnings=notes)
    except ResultsError as exc:
        print(f"results error: {exc}", file=sys.stderr)
        return 2
    if not rows:
        print("no results to report" + (f" for run {args.run_id}" if args.run_id else ""), file=sys.stderr)
        return 2
    report = build_report(rows, baseline=args.baseline, warnings=notes)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render_markdown(report), end="")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except PlanError as exc:
        print(f"plan error: {exc}", file=sys.stderr)
        return 2
    except WorktreeError as exc:
        print(f"git error: {exc}", file=sys.stderr)
        return 2
    except StateError as exc:
        print(f"state error: {exc}", file=sys.stderr)
        return 2
    except GitHubError as exc:
        print(f"github error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
