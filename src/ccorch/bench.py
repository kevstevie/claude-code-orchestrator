"""Benchmark cases for evaluating the harness (`ccorch eval`).

A case is a directory:

    case.toml     id, description, check (hidden check command), visible_check, timeout_seconds
    plan.toml     the task list every condition gets (plan.json also works)
    repo/         the starting files; each trial copies them into a new git repository
    hidden/       tests copied in only after a run, so no agent ever sees them
    solution/     optional reference solution, used to check that the case can be solved

A fair case fails its hidden check at the start and passes it once the solution is applied;
`check_case` verifies both without running claude. The solution and the hidden tests are copied
over the starting files, so they can add or replace files but not delete them. Cases may not
contain symlinks or `.git` directories, so nothing is copied from outside the case.
"""

from __future__ import annotations

import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .proc import CommandResult, CommandRunner
from .tasks import TASK_ID_RE, Plan, PlanError, load_plan

CASE_FILE = "case.toml"
CASE_KEYS = {"id", "description", "check", "visible_check", "timeout_seconds"}


class BenchError(ValueError):
    pass


@dataclass(frozen=True)
class BenchCase:
    id: str
    path: Path
    plan: Plan
    check: tuple[str, ...]
    description: str = ""
    visible_check: tuple[str, ...] = ()
    timeout_seconds: int = 600

    @property
    def repo_dir(self) -> Path:
        return self.path / "repo"

    @property
    def hidden_dir(self) -> Path:
        return self.path / "hidden"

    @property
    def solution_dir(self) -> Path | None:
        path = self.path / "solution"
        return path if path.is_dir() else None


def _commands(data: dict[str, Any], key: str, where: Path, required: bool) -> tuple[str, ...]:
    value = data.get(key)
    if value is None:
        if required:
            raise BenchError(f"{where}: `{key}` is required (a command as a list of strings)")
        return ()
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        raise BenchError(f"{where}: `{key}` must be a non-empty list of non-empty strings")
    return tuple(value)


def load_case(path: Path | str) -> BenchCase:
    path = Path(path)
    case_file = path / CASE_FILE
    try:
        data = tomllib.loads(case_file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BenchError(f"{path}: no {CASE_FILE}") from exc
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise BenchError(f"{case_file}: {exc}") from exc
    unknown = sorted(set(data) - CASE_KEYS)
    if unknown:
        raise BenchError(f"{case_file}: unknown key(s): {', '.join(unknown)}")
    case_id = data.get("id", path.resolve().name)
    if not isinstance(case_id, str) or not TASK_ID_RE.fullmatch(case_id):
        hint = "" if "id" in data else "; set `id` in case.toml when the folder name is not a valid id"
        raise BenchError(
            f"{case_file}: id must be lowercase letters, digits and dashes, at most 48 (got {case_id!r}){hint}"
        )
    description = data.get("description", "")
    if not isinstance(description, str):
        raise BenchError(f"{case_file}: description must be a string")
    timeout = data.get("timeout_seconds", 600)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise BenchError(f"{case_file}: timeout_seconds must be a positive whole number")
    plans = [p for p in (path / "plan.toml", path / "plan.json") if p.is_file()]
    if len(plans) != 1:
        raise BenchError(f"{path}: needs exactly one of plan.toml or plan.json")
    try:
        plan = load_plan(plans[0])
    except PlanError as exc:
        raise BenchError(str(exc)) from exc
    for sub in ("repo", "hidden"):
        if not (path / sub).is_dir() or (path / sub).is_symlink():
            raise BenchError(f"{path}: missing the {sub}/ directory")
    for sub in ("repo", "hidden", "solution"):
        if (path / sub).exists():
            _check_tree(path / sub)
    if not any(p.is_file() for p in (path / "hidden").rglob("*")):
        raise BenchError(f"{path}: hidden/ has no files; the hidden tests are what a trial is graded on")
    return BenchCase(
        id=case_id,
        path=path,
        plan=plan,
        check=_commands(data, "check", case_file, required=True),
        description=description,
        visible_check=_commands(data, "visible_check", case_file, required=False),
        timeout_seconds=timeout,
    )


def _check_tree(root: Path) -> None:
    """Reject what could reach outside a trial: symlinks (to anywhere) and git metadata."""
    if root.is_symlink():
        raise BenchError(f"{root}: symlinks are not allowed in a case")
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            entry = Path(current, name)
            if entry.is_symlink():
                raise BenchError(f"{entry}: symlinks are not allowed in a case")
            if name == ".git":
                raise BenchError(f"{entry}: a case may not contain git metadata (.git)")


def case_dirs(path: Path | str) -> list[Path]:
    """The case directories under `path` (or `path` itself when it is a case)."""
    path = Path(path)
    if (path / CASE_FILE).is_file():
        return [path]
    if not path.is_dir():
        raise BenchError(f"{path}: not a directory")
    found = sorted(p for p in path.iterdir() if (p / CASE_FILE).is_file())
    if not found:
        raise BenchError(f"{path}: no case directories (each needs a {CASE_FILE})")
    return found


def load_bench(path: Path | str) -> list[BenchCase]:
    cases = [load_case(p) for p in case_dirs(path)]
    seen: set[str] = set()
    for case in cases:
        if case.id in seen:
            raise BenchError(f"two cases share the id {case.id!r}")
        seen.add(case.id)
    return cases


def overlay(src: Path, dest: Path) -> None:
    """Copy the files under `src` into `dest`, replacing files that are already there."""
    shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True)


def git(runner: CommandRunner, cwd: Path, *args: str) -> str:
    result = runner.run(["git", *args], cwd=cwd, timeout=120)
    if result.returncode != 0:
        raise BenchError(f"git {' '.join(args)} failed in {cwd}: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def materialize(case: BenchCase, dest: Path, runner: CommandRunner, base_branch: str = "main") -> str:
    """Make `dest` a new git repository holding the case's starting files; returns its commit."""
    if dest.exists() and any(dest.iterdir()):
        raise BenchError(f"{dest} already exists and is not empty")
    overlay(case.repo_dir, dest)
    git(runner, dest, "init", "-q", "-b", base_branch)
    git(runner, dest, "config", "user.name", "ccorch eval")
    git(runner, dest, "config", "user.email", "ccorch-eval@localhost")
    git(runner, dest, "config", "commit.gpgsign", "false")
    # running the tests leaves bytecode that would otherwise be committed with the work; info/exclude
    # is shared by every worktree and is not part of the case's files
    exclude = dest / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as f:
        f.write("__pycache__/\n*.pyc\n")
    # -f: files matched by the case's own .gitignore are part of the start too, so every condition
    # (worktrees are built from this commit) sees the same files
    git(runner, dest, "add", "-A", "-f")
    git(runner, dest, "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-verify", "--allow-empty",
        "-m", f"start of case {case.id}")
    return git(runner, dest, "rev-parse", "HEAD")


def run_command(case: BenchCase, command: tuple[str, ...], cwd: Path, runner: CommandRunner) -> CommandResult:
    return runner.run(list(command), cwd=cwd, timeout=case.timeout_seconds)


def outcome(result: CommandResult) -> str:
    if result.timed_out:
        return "timed out"
    if result.returncode == 0:
        return "passed"
    return f"failed (exit {result.returncode})"


@dataclass
class CaseCheck:
    case_id: str
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # what happened, for a human to judge
    verified: bool = False  # the reference solution was shown to pass

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def status(self) -> str:
        if self.problems:
            return "NOT OK"
        return "ok" if self.verified else "unverified"


def last_line(result: CommandResult) -> str:
    lines = [l for l in (result.stdout + "\n" + result.stderr).splitlines() if l.strip()]
    return lines[-1].strip()[:200] if lines else "(no output)"


def check_case(case: BenchCase, workdir: Path, runner: CommandRunner) -> CaseCheck:
    """Check that the hidden check fails at the start and passes with the reference solution."""
    report = CaseCheck(case.id)
    start = workdir / case.id / "start"
    start.mkdir(parents=True)
    materialize(case, start, runner)
    if case.visible_check:
        visible = run_command(case, case.visible_check, start, runner)
        if visible.returncode in (126, 127):
            report.problems.append(f"the visible check could not start: {last_line(visible)}")
    overlay(case.hidden_dir, start)
    result = run_command(case, case.check, start, runner)
    # a failure can also come from a broken environment (a missing test runner, no tests found),
    # so show why it failed
    report.notes.append(f"at the start the hidden check {outcome(result)}: {last_line(result)}")
    if result.returncode == 0:
        report.problems.append("the hidden check already passes at the start, so the case measures nothing")
    elif result.timed_out:
        report.problems.append(f"the hidden check timed out at the start (timeout_seconds = {case.timeout_seconds})")
    elif result.returncode in (126, 127):
        report.problems.append(f"the hidden check could not start: {last_line(result)}")

    if case.solution_dir is None:
        report.warnings.append(
            "no solution/ directory: nothing shows the case can be solved, or that the start fails for the right reason"
        )
        return report
    solved = workdir / case.id / "solved"
    solved.mkdir(parents=True)
    materialize(case, solved, runner)
    overlay(case.solution_dir, solved)
    if case.visible_check:
        visible = run_command(case, case.visible_check, solved, runner)
        if visible.returncode != 0:
            report.problems.append(f"the visible check {outcome(visible)} with the solution applied: {last_line(visible)}")
    overlay(case.hidden_dir, solved)
    result = run_command(case, case.check, solved, runner)
    if result.returncode != 0:
        report.problems.append(f"the hidden check {outcome(result)} with the solution applied: {last_line(result)}")
    report.verified = not report.problems
    return report
