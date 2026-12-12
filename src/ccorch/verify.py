"""Run the configured verification command (tests, lint, build) in a task's worktree."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .config import VerifyConfig
from .proc import TIMEOUT_RETURNCODE, CommandRunner
from .runlog import RunRecorder
from .tasks import Task

OUTPUT_TAIL = 6000


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    returncode: int
    output: str  # tail of stdout and stderr
    duration_seconds: float
    could_not_start: bool = False  # the command itself is missing or not executable

    @property
    def timed_out(self) -> bool:
        return self.returncode == TIMEOUT_RETURNCODE


class Verifier:
    def __init__(self, config: VerifyConfig, runner: CommandRunner, recorder: RunRecorder | None = None):
        self.config = config
        self.runner = runner
        self.recorder = recorder

    @property
    def command_text(self) -> str:
        return " ".join(self.config.command)

    def run(self, task_id: str, cwd: Path) -> VerifyResult:
        started = time.monotonic()
        result = self.runner.run(list(self.config.command), cwd=cwd, timeout=self.config.timeout_seconds)
        output = "\n".join(part for part in (result.stdout, result.stderr) if part and part.strip())
        verdict = VerifyResult(
            ok=result.returncode == 0,
            returncode=result.returncode,
            output=output[-OUTPUT_TAIL:],
            duration_seconds=round(time.monotonic() - started, 1),
            # the runner reports a command it could not launch as 126/127 with only an OS error
            could_not_start=result.returncode in (126, 127) and not result.stdout and _os_error(result.stderr),
        )
        if self.recorder is not None:
            self.recorder.record(task_id, "verify", {
                "cwd": str(cwd),
                "args": list(self.config.command),
                "ok": verdict.ok,
                "exit_code": verdict.returncode,
                "duration_seconds": verdict.duration_seconds,
                "output": verdict.output,
            })
        return verdict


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


def verify_fix_prompt(task: Task, command: str, result: VerifyResult, include_task: bool = False) -> str:
    lines = [f"The verification command for task {task.id} ({task.title}) did not pass: {describe(result, command)}."]
    if include_task:  # no session to resume, so restate what the task was
        lines += ["", "The task was:", task.prompt]
    lines += [
        "",
        "End of its output:",
        "```",
        result.output or "(no output)",
        "```",
        "",
        "Fix the code so the command passes. Do not delete, skip or weaken tests or checks to make it pass. "
        f"Run `{command}` yourself before finishing, and summarize what you changed.",
    ]
    return "\n".join(lines)


def format_verify_comment(result: VerifyResult, command: str, max_rounds: int) -> str:
    """PR comment for the outcome of a verification loop."""
    if result.ok:
        return f"**Verification:** {describe(result, command)}."
    if result.could_not_start:
        reason = "Check `verify.command` in the config; this needs a human decision."
    else:
        reason = f"The worker could not make it pass within {max_rounds} fix round(s), so this needs a human decision."
    return "\n".join([
        f"**Verification:** {describe(result, command)}. {reason}",
        "",
        "<details><summary>End of output</summary>",
        "",
        "```",
        result.output[-3000:] or "(no output)",
        "```",
        "</details>",
    ])
