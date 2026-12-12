"""Run the configured verification command (tests, lint, build) in a task's worktree."""

from __future__ import annotations

import re
import shlex
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .agent import task_prompt
from .config import ConfigError, VerifyConfig
from .proc import CommandRunner
from .runlog import RunRecorder
from .tasks import Task

OUTPUT_TAIL = 6000


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    returncode: int
    output: str  # tails of stdout and stderr
    duration_seconds: float
    timed_out: bool = False
    could_not_start: bool = False  # the command itself is missing or not executable


class Verifier:
    def __init__(self, config: VerifyConfig, runner: CommandRunner, recorder: RunRecorder | None = None):
        self.config = config
        self.runner = runner
        self.recorder = recorder

    @property
    def command_text(self) -> str:
        """The command as one line a person (or an agent) can paste into a shell."""
        return shlex.join(self.config.command)

    def check_available(self) -> None:
        """Fail before any paid agent run when the command is plainly missing.

        A command with a slash is relative to each task's worktree and only checked when it runs.
        """
        program = self.config.command[0] if self.config.command else ""
        if program and "/" not in program and shutil.which(program) is None:
            raise ConfigError(f"verify.command: {program!r} was not found on PATH")

    def run(self, task_id: str, cwd: Path) -> VerifyResult:
        started = time.monotonic()
        result = self.runner.run(list(self.config.command), cwd=cwd, timeout=self.config.timeout_seconds)
        verdict = VerifyResult(
            ok=result.returncode == 0 and not result.timed_out,
            returncode=result.returncode,
            output=_tails(result.stdout, result.stderr),
            duration_seconds=round(time.monotonic() - started, 1),
            timed_out=result.timed_out,
            # the runner reports a command it could not launch as 126/127 with only an OS error
            could_not_start=result.returncode in (126, 127) and not result.stdout and _os_error(result.stderr),
        )
        if self.recorder is not None:
            self.recorder.record(task_id, "verify", {
                "cwd": str(cwd),
                "args": list(self.config.command),
                "ok": verdict.ok,
                "exit_code": verdict.returncode,
                "timed_out": verdict.timed_out,
                "duration_seconds": verdict.duration_seconds,
                "output": verdict.output,
            })
        return verdict


def _tails(stdout: str, stderr: str) -> str:
    """Keep the end of each stream, so a noisy stdout cannot hide the error on stderr."""
    parts = [(name, text.strip()) for name, text in (("stdout", stdout), ("stderr", stderr)) if text and text.strip()]
    if len(parts) == 1:
        return parts[0][1][-OUTPUT_TAIL:]
    budget = OUTPUT_TAIL // 2
    return "\n".join(f"--- {name} ---\n{text[-budget:]}" for name, text in parts)


def _os_error(stderr: str) -> bool:
    return stderr.startswith("[Errno") or stderr.startswith("working directory does not exist")


def describe(result: VerifyResult, command: str) -> str:
    if result.ok:
        return f"`{command}` passed"
    if result.could_not_start:
        return f"`{command}` could not be started ({result.output.strip()})"
    if result.timed_out:
        return f"`{command}` timed out"
    return f"`{command}` failed (exit {result.returncode})"


def fenced(text: str) -> list[str]:
    """Lines of a code block that the text itself cannot close early."""
    longest = max((len(run) for run in re.findall(r"`{3,}", text)), default=2)
    fence = "`" * (longest + 1)
    return [fence, text, fence]


def verify_fix_prompt(
    task: Task, command: str, result: VerifyResult, include_task: bool = False, goal: str = ""
) -> str:
    lines = [f"The verification command for task {task.id} ({task.title}) did not pass: {describe(result, command)}."]
    if include_task:  # a new session: restate the task exactly as the first run got it
        lines += ["", "The task was:", "", task_prompt(task, goal)]
    lines += ["", "End of its output:"] + fenced(result.output or "(no output)") + [
        "",
        "Fix the code so the command passes. Do not delete, skip or weaken tests or checks to make it pass. "
        f"You can run `{command}` to check your fix; delete any report or output files it creates. "
        "Summarize what you changed.",
    ]
    return "\n".join(lines)


def format_verify_comment(result: VerifyResult, command: str, reason: str = "") -> str:
    """PR comment for the outcome of a verification loop; `reason` says why it stopped on a failure."""
    if result.ok:
        return f"**Verification:** {describe(result, command)}."
    lines = [f"**Verification:** {describe(result, command)}. {reason or 'This needs a human decision.'}"]
    lines += ["", "<details><summary>End of output</summary>", ""]
    lines += fenced(result.output[-3000:] or "(no output)")
    lines += ["</details>"]
    return "\n".join(lines)
