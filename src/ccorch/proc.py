"""Thin, injectable wrapper around subprocess so the harness can be tested without real tools."""

from __future__ import annotations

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
    """Runs commands with subprocess.run, capturing text output. Never raises on non-zero exit."""

    def run(
        self,
        args: Sequence[str],
        cwd: Path | str | None = None,
        input: str | None = None,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        argv = tuple(str(a) for a in args)
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd) if cwd is not None else None,
                input=input,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=dict(env) if env is not None else None,
            )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(argv, TIMEOUT_RETURNCODE, _text(exc.stdout), f"timed out after {timeout}s")
        except FileNotFoundError as exc:
            return CommandResult(argv, 127, "", str(exc))
        return CommandResult(argv, proc.returncode, proc.stdout, proc.stderr)


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value
