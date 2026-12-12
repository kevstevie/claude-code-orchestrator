"""GitHub integration through the `gh` CLI: an issue and a pull request per task."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .config import GitHubConfig
from .proc import CommandError, CommandRunner
from .tasks import Task

URL_NUMBER_RE = re.compile(r"/(?:issues|pull)/(\d+)\s*$")


class GitHubError(RuntimeError):
    pass


@dataclass(frozen=True)
class Ref:
    number: int
    url: str


class GitHubClient:
    def __init__(self, config: GitHubConfig, runner: CommandRunner, cwd: Path | None = None):
        self.config = config
        self.runner = runner
        self.cwd = cwd

    def _gh(self, args: Sequence[str], body: str | None = None, cwd: Path | None = None) -> str:
        argv = ["gh", *args]
        if self.config.repo:
            argv += ["--repo", self.config.repo]
        result = self.runner.run(argv, cwd=cwd or self.cwd, input=body)
        try:
            result.check()
        except CommandError as exc:
            raise GitHubError(str(exc)) from exc
        return result.stdout

    def ensure_labels(self) -> None:
        for label in self.config.labels:
            self._gh(["label", "create", label, "--force", "--color", "5319e7",
                      "--description", "Created by claude-code-orchestrator"])

    def create_issue(self, title: str, body: str) -> Ref:
        args = ["issue", "create", "--title", title, "--body-file", "-"]
        for label in self.config.labels:
            args += ["--label", label]
        return _ref(self._gh(args, body=body))

    def create_pr(self, branch: str, base: str, title: str, body: str, cwd: Path | None = None) -> Ref:
        args = ["pr", "create", "--head", branch, "--base", base, "--title", title, "--body-file", "-"]
        if self.config.draft:
            args.append("--draft")
        for label in self.config.labels:
            args += ["--label", label]
        return _ref(self._gh(args, body=body, cwd=cwd))

    def comment_pr(self, number: int, body: str) -> None:
        self._gh(["pr", "comment", str(number), "--body-file", "-"], body=body)


def _ref(stdout: str) -> Ref:
    lines = [line.strip() for line in stdout.strip().splitlines() if line.strip()]
    for line in reversed(lines):
        match = URL_NUMBER_RE.search(line)
        if match:
            return Ref(number=int(match.group(1)), url=line)
    raise GitHubError(f"could not find an issue/PR URL in gh output: {stdout.strip()[:200]}")


MARKER = "<!-- ccorch -->"


def issue_body(task: Task, goal: str = "") -> str:
    lines = [MARKER]
    if goal:
        lines += [f"**Goal:** {goal}", ""]
    lines += ["## Task", "", task.prompt]
    if task.acceptance:
        lines += ["", "## Acceptance criteria", ""] + [f"- [ ] {item}" for item in task.acceptance]
    if task.depends_on:
        lines += ["", f"Depends on: {', '.join(f'`{d}`' for d in task.depends_on)}"]
    lines += ["", f"_Task `{task.id}` created by claude-code-orchestrator._"]
    return "\n".join(lines)


def pr_body(task: Task, summary: str, issue_number: int | None, dependency_prs: Sequence[int] = ()) -> str:
    lines = [MARKER]
    if issue_number:
        lines += [f"Closes #{issue_number}", ""]
    if dependency_prs:
        lines += ["Builds on " + ", ".join(f"#{n}" for n in dependency_prs) + " (merge those first).", ""]
    lines += ["## Summary from the agent", "", summary.strip() or "_No summary._"]
    lines += ["", f"_Task `{task.id}` implemented by a Claude Code agent via claude-code-orchestrator._"]
    return "\n".join(lines)
