"""Run Claude Code headlessly (`claude -p ... --output-format json`) and parse the result."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .config import AgentConfig
from .proc import CommandResult, CommandRunner
from .runlog import RunRecorder
from .tasks import Task


@dataclass(frozen=True)
class Usage:
    """Token counts of one or more claude runs, as reported in the result's `usage`.

    `input_tokens` counts only uncached input; cached input is split into tokens written to the
    prompt cache and tokens read from it.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens

    @property
    def cache_hit_ratio(self) -> float | None:
        """Share of all input tokens served from the prompt cache (None without any input)."""
        total = self.total_input_tokens
        return self.cache_read_tokens / total if total else None

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_write_tokens + other.cache_write_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_read_tokens": self.cache_read_tokens,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Usage":
        """Read `usage` from the CLI's JSON result; missing or malformed counts become 0."""
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return cls()
        return cls(
            _count(usage.get("input_tokens")),
            _count(usage.get("output_tokens")),
            _count(usage.get("cache_creation_input_tokens")),
            _count(usage.get("cache_read_input_tokens")),
        )


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value != value or value < 0 or value == float("inf"):  # nan, negative, inf
        return 0
    return int(value)


@dataclass(frozen=True)
class AgentResult:
    ok: bool
    text: str
    session_id: str | None = None
    cost_usd: float = 0.0
    num_turns: int = 0
    error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    usage: Usage = field(default_factory=Usage)


class ClaudeAgent:
    """Invokes the Claude Code CLI in print mode inside a working directory.

    The prompt is sent on stdin rather than as an argument, so long prompts (a review prompt
    carries a whole diff) cannot hit the OS limit on argument length, and a prompt that starts
    with "-" is never parsed as a flag.
    """

    def __init__(self, config: AgentConfig, runner: CommandRunner, recorder: RunRecorder | None = None):
        self.config = config
        self.runner = runner
        self.recorder = recorder

    def build_args(
        self,
        *,
        resume: str | None = None,
        allowed_tools: Sequence[str] | None = None,
        permission_mode: str | None = None,
        append_system_prompt: str | None = None,
        disallowed_tools: Sequence[str] = (),
        include_extra_args: bool = True,
    ) -> list[str]:
        cfg = self.config
        args = [*cfg.command, "-p", "--output-format", "json"]
        args += ["--permission-mode", permission_mode or cfg.permission_mode]
        tools = cfg.allowed_tools if allowed_tools is None else allowed_tools
        if tools:
            args += ["--allowedTools", ",".join(tools)]
        if disallowed_tools:
            args += ["--disallowedTools", ",".join(disallowed_tools)]
        if cfg.model:
            args += ["--model", cfg.model]
        if cfg.max_budget_usd is not None:
            args += ["--max-budget-usd", f"{cfg.max_budget_usd:g}"]
        if append_system_prompt:
            args += ["--append-system-prompt", append_system_prompt]
        if resume:
            args += ["--resume", resume]
        if cfg.isolated:
            # applies to read-only runs too: user hooks and MCP servers can write into the checkout
            args += ["--setting-sources", "project,local", "--strict-mcp-config"]
        if include_extra_args:
            args += list(cfg.extra_args)
        return args

    def run(self, prompt: str, cwd: Path, *, label: tuple[str, str] | None = None, **options: Any) -> AgentResult:
        """Run claude once. `label` is (task id, kind of run) for the run log."""
        args = self.build_args(**options)
        started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        started = time.monotonic()
        result = self.runner.run(args, cwd=cwd, input=prompt, timeout=self.config.timeout_seconds)
        agent_result = interpret(result)
        if self.recorder is not None and label is not None:
            raw = {k: v for k, v in (agent_result.raw or {}).items() if k != "result"}
            self.recorder.record(label[0], label[1], {
                "started_at": started_at,
                "cwd": str(cwd),
                "args": args,
                "duration_seconds": round(time.monotonic() - started, 1),
                "ok": agent_result.ok,
                "exit_code": result.returncode,
                "session_id": agent_result.session_id,
                "cost_usd": agent_result.cost_usd,
                "num_turns": agent_result.num_turns,
                "usage": agent_result.usage.to_dict(),
                "error": agent_result.error,
                "prompt": prompt,
                "result": agent_result.text,
                "raw": raw,
                "stderr_tail": (result.stderr or "")[-STDERR_TAIL:],
            })
        return agent_result


STDERR_TAIL = 4000


def interpret(result: CommandResult) -> AgentResult:
    """Turn the output of `claude -p --output-format json` into an AgentResult."""
    payload = parse_json_output(result.stdout)
    if payload is None:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        return AgentResult(ok=False, text="", error=f"exit {result.returncode}: {detail or 'no output'}")
    is_error = bool(payload.get("is_error")) or result.returncode != 0
    text = str(payload.get("result") or "")
    return AgentResult(
        ok=not is_error,
        text=text,
        session_id=payload.get("session_id"),
        cost_usd=float(payload.get("total_cost_usd") or 0.0),
        num_turns=int(payload.get("num_turns") or 0),
        error=_error_text(payload, text, result.returncode, result.stderr) if is_error else None,
        raw=payload,
        usage=Usage.from_payload(payload),
    )


def _error_text(payload: dict[str, Any], text: str, returncode: int, stderr: str) -> str:
    """Best available reason for a failed run (error results often carry no `result` text)."""
    parts = []
    subtype = payload.get("subtype")
    if subtype and subtype != "success":
        parts.append(str(subtype))
    errors = payload.get("errors")
    if isinstance(errors, list):
        parts += [str(e) for e in errors if e]
    if text:
        parts.append(text)
    if not parts:
        parts.append((stderr or "").strip()[-500:] or f"exit {returncode}")
    return ": ".join(parts)


def parse_json_output(stdout: str) -> dict[str, Any] | None:
    """Parse the CLI's JSON result. Tolerates log lines before the final JSON object."""
    text = stdout.strip()
    if not text:
        return None
    candidates = [text] + [line for line in reversed(text.splitlines()) if line.lstrip().startswith("{")]
    fallback: dict[str, Any] | None = None
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, list):  # stream-json style: take the last result message
            value = next(
                (i for i in reversed(value) if isinstance(i, dict) and i.get("type") == "result"), None
            )
        if not isinstance(value, dict):
            continue
        if value.get("type") == "result":
            return value
        if fallback is None:
            fallback = value
    return fallback


# Tools a read-only run (planner, reviewer) must never use, whatever the permission mode.
WRITE_TOOLS = ("Edit", "Write", "NotebookEdit", "Bash")


def read_only_tools(tools) -> list[str]:
    return [t for t in tools if t not in WRITE_TOOLS]


WORKER_SYSTEM_PROMPT = (
    "You are one worker in an automated multi-agent harness. Work only inside the current "
    "directory, which is a git worktree dedicated to your task. Do not run git commit, git push "
    "or create pull requests: the harness commits and publishes your changes. Keep changes focused "
    "on the task, add or update tests, and run them before you finish. End with a short summary of "
    "what you changed and how you verified it."
)


def task_prompt(task: Task, goal: str = "") -> str:
    lines = []
    if goal:
        lines += [f"Overall project goal: {goal}", ""]
    lines += [f"Task ID: {task.id}", f"Task: {task.title}", "", task.prompt]
    if task.acceptance:
        lines += ["", "Acceptance criteria:"] + [f"- {item}" for item in task.acceptance]
    return "\n".join(lines)


def fix_prompt(
    task: Task, review_comments: Sequence[str], summary: str = "", include_task: bool = False, goal: str = ""
) -> str:
    lines = [
        f"A reviewer looked at your changes for task {task.id} ({task.title}) and requested changes.",
    ]
    if include_task:  # a new session: restate the task exactly as the first run got it
        lines += ["", "The task was:", "", task_prompt(task, goal)]
    if summary:
        lines += ["", f"Review summary: {summary}"]
    if review_comments:
        lines += ["", "Address each point:"] + [f"- {c}" for c in review_comments]
    lines += ["", "Update the code and tests, run the tests, and summarize what you changed."]
    return "\n".join(lines)
