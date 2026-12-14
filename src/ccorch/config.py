"""Configuration loaded from orchestrator.toml."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, get_type_hints

DEFAULT_CONFIG_NAME = "orchestrator.toml"

# Choices accepted by `claude --permission-mode`.
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "manual", "plan")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AgentConfig:
    """How to invoke Claude Code headlessly (`claude -p`)."""

    command: tuple[str, ...] = ("claude",)
    model: str | None = None
    permission_mode: str = "acceptEdits"
    allowed_tools: tuple[str, ...] = ("Read", "Edit", "Write", "Glob", "Grep", "Bash")
    max_budget_usd: float | None = None
    timeout_seconds: int = 1800
    extra_args: tuple[str, ...] = ()
    # Fix rounds continue the worker's session (its earlier conversation can come from the prompt
    # cache). False starts every fix round in a new session, e.g. to measure what resuming saves.
    resume_sessions: bool = True
    # Ignore user-level settings, hooks and MCP servers, so only the project's own config applies.
    isolated: bool = False

    def __post_init__(self) -> None:
        if not self.command:
            raise ConfigError("agent.command must not be empty")
        if self.permission_mode not in PERMISSION_MODES:
            raise ConfigError(
                f"agent.permission_mode must be one of {', '.join(PERMISSION_MODES)} "
                f"(got {self.permission_mode!r})"
            )
        if self.timeout_seconds <= 0:
            raise ConfigError("agent.timeout_seconds must be > 0")
        if self.max_budget_usd is not None and self.max_budget_usd <= 0:
            raise ConfigError("agent.max_budget_usd must be > 0 when set")


@dataclass(frozen=True)
class GitConfig:
    base_branch: str = "main"
    branch_prefix: str = "ccorch/"
    worktree_dir: str = ".ccorch/worktrees"
    remote: str = "origin"


@dataclass(frozen=True)
class GitHubConfig:
    enabled: bool = False
    repo: str | None = None
    labels: tuple[str, ...] = ("ccorch",)
    draft: bool = True
    ready_when_approved: bool = False


@dataclass(frozen=True)
class ReviewConfig:
    enabled: bool = True
    max_fix_rounds: int = 2
    allowed_tools: tuple[str, ...] = ("Read", "Glob", "Grep")


@dataclass(frozen=True)
class VerifyConfig:
    command: tuple[str, ...] = ()
    max_fix_rounds: int = 2
    timeout_seconds: int = 900


@dataclass(frozen=True)
class PlannerConfig:
    max_tasks: int = 8
    allowed_tools: tuple[str, ...] = ("Read", "Glob", "Grep")


@dataclass(frozen=True)
class Config:
    max_parallel: int = 2
    state_dir: str = ".ccorch"
    max_total_cost_usd: float | None = None
    agent: AgentConfig = field(default_factory=AgentConfig)
    git: GitConfig = field(default_factory=GitConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    planner: PlannerConfig = field(default_factory=PlannerConfig)
    verify: VerifyConfig = field(default_factory=VerifyConfig)

    def __post_init__(self) -> None:
        if self.max_parallel < 1:
            raise ConfigError("max_parallel must be >= 1")
        if self.max_total_cost_usd is not None and not (
            math.isfinite(self.max_total_cost_usd) and self.max_total_cost_usd > 0
        ):
            raise ConfigError("max_total_cost_usd must be a positive number when set")
        if self.review.max_fix_rounds < 0:
            raise ConfigError("review.max_fix_rounds must be >= 0")
        if self.planner.max_tasks < 1:
            raise ConfigError("planner.max_tasks must be >= 1")
        if self.verify.max_fix_rounds < 0:
            raise ConfigError("verify.max_fix_rounds must be >= 0")
        if self.verify.timeout_seconds < 1:
            raise ConfigError("verify.timeout_seconds must be >= 1")
        if any(not part for part in self.verify.command):
            raise ConfigError("verify.command must not contain empty strings")


def load_config(path: Path | str | None = None) -> Config:
    """Load config from a TOML file. A missing default file yields the defaults."""
    if path is None:
        path = Path(DEFAULT_CONFIG_NAME)
        if not path.exists():
            return Config()
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    return config_from_dict(data)


def config_from_dict(data: dict[str, Any]) -> Config:
    return _build(Config, data, "")


def _build(cls: type, data: Any, prefix: str) -> Any:
    if not isinstance(data, dict):
        raise ConfigError(f"[{prefix.rstrip('.') or 'root'}] must be a table")
    hints = get_type_hints(cls)
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(f"unknown config key(s): {', '.join(prefix + k for k in unknown)}")
    kwargs: dict[str, Any] = {}
    for name, value in data.items():
        hint = hints[name]
        if is_dataclass(hint):
            kwargs[name] = _build(hint, value, f"{prefix}{name}.")
        else:
            kwargs[name] = _check_type(value, hint, prefix + name)
    return cls(**kwargs)


def _check_type(value: Any, hint: Any, key: str) -> Any:
    text = str(hint)
    if hint is bool:
        ok = isinstance(value, bool)
    elif hint is int:
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif hint is str:
        ok = isinstance(value, str)
    elif text == "tuple[str, ...]":
        ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
        value = tuple(value) if ok else value
    elif text == "str | None":
        ok = isinstance(value, str)
    elif text == "float | None":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        value = float(value) if ok else value
    else:  # pragma: no cover - guards against new field types without a check
        raise ConfigError(f"unsupported config type for {key}: {hint}")
    if not ok:
        expected = "list of strings" if text == "tuple[str, ...]" else text
        raise ConfigError(f"invalid value for {key}: {value!r} (expected {expected})")
    return value


EXAMPLE_CONFIG = """\
# claude-code-orchestrator configuration
max_parallel = 2          # how many Claude Code agents run at once
state_dir = ".ccorch"     # where the run state file (state.json) is kept
# max_total_cost_usd = 20.0   # stop starting paid runs once one `ccorch run` has spent this much

[agent]
command = ["claude"]      # headless Claude Code CLI
# model = "sonnet"     # any model alias the claude CLI accepts
permission_mode = "acceptEdits"   # see claude --help for --permission-mode
allowed_tools = ["Read", "Edit", "Write", "Glob", "Grep", "Bash"]
# max_budget_usd = 5.0    # per agent run
timeout_seconds = 1800
resume_sessions = true    # fix rounds continue the worker's session; false starts a new one each time
isolated = false          # true: skip user-level settings, hooks and MCP servers (`ccorch eval` always does)

[git]
base_branch = "main"
branch_prefix = "ccorch/"
worktree_dir = ".ccorch/worktrees"   # one checkout per task, relative to the repo root
remote = "origin"

[github]
enabled = false           # true: create an issue and a PR per task via the gh CLI
# repo = "owner/name"     # default: the repo gh infers from the current directory
labels = ["ccorch"]
draft = true
ready_when_approved = false   # true: mark the draft PR ready once the review approves (needs [review] enabled; merging stays manual)

[review]
enabled = true            # a second, read-only Claude Code run reviews each diff
max_fix_rounds = 2        # times the worker may address review comments
allowed_tools = ["Read", "Glob", "Grep"]

[planner]                 # `ccorch plan` asks a read-only run to split a goal into tasks
max_tasks = 8
allowed_tools = ["Read", "Glob", "Grep"]

[verify]                  # a command that must pass in the task's worktree before review
command = []              # e.g. ["python3", "-m", "pytest", "-q"]; empty = no verification
max_fix_rounds = 2        # times the worker may fix a failing verification
timeout_seconds = 900
"""
