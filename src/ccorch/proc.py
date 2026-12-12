"""Thin, injectable wrapper around subprocess so the harness can be tested without real tools."""

from __future__ import annotations

import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol, Sequence


class CommandError(RuntimeError):
    def __init__(self, result: "CommandResult"):
        self.result = result
        cmd = " ".join(result.args)
        detail = (result.stderr or result.stdout).strip()
        super().__init__(f"command failed ({result.returncode}): {cmd}\n{detail}")


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def check(self) -> "CommandResult":
        if not self.ok:
            raise CommandError(self)
        return self


class CommandRunner(Protocol):
    def run(
        self,
        args: Sequence[str],
        cwd: Path | str | None = None,
        input: str | None = None,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult: ...


TIMEOUT_RETURNCODE = 124


class SubprocessRunner:
    """Runs commands capturing text output.

    Never raises for a failed, missing or timed-out command: those come back as a CommandResult.
    Each command runs in its own process group, so a timeout also stops anything it started
    (for example shell commands a Claude Code agent launched).
    """

    def run(
        self,
        args: Sequence[str],
        cwd: Path | str | None = None,
        input: str | None = None,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        argv = tuple(str(a) for a in args)
        if cwd is not None and not Path(cwd).is_dir():
            return CommandResult(argv, 126, "", f"working directory does not exist: {cwd}")
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd) if cwd is not None else None,
                stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=dict(env) if env is not None else None,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            return CommandResult(argv, 127, "", str(exc))
        except OSError as exc:  # e.g. permission denied, exec format error
            return CommandResult(argv, 126, "", str(exc))
        try:
            stdout, stderr = proc.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            stdout, stderr = proc.communicate()
            note = f"timed out after {timeout}s"
            stderr = _text(stderr)
            return CommandResult(argv, TIMEOUT_RETURNCODE, _text(stdout), f"{stderr}\n{note}" if stderr.strip() else note,
                                 timed_out=True)
        return CommandResult(argv, proc.returncode, stdout, stderr)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value
