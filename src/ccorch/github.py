"""GitHub integration through the `gh` CLI: an issue and a pull request per task."""

from __future__ import annotations

import json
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
        """Create configured labels that do not exist yet (needs no label rights when all exist)."""
        if not self.config.labels:
            return
        existing = {item["name"] for item in self._json(["label", "list", "--limit", "500", "--json", "name"])}
        for label in self.config.labels:
            if label not in existing:
                self._gh(["label", "create", label, "--color", "5319e7",
                          "--description", "Created by claude-code-orchestrator"])

    def _json(self, args: Sequence[str]) -> list[dict]:
        out = self._gh(args)
        try:
            value = json.loads(out or "[]")
        except json.JSONDecodeError as exc:
            raise GitHubError(f"unexpected gh output: {out[:200]}") from exc
        return value if isinstance(value, list) else []

    def find_task_issue(self, task_id: str) -> Ref | None:
        """An open issue this harness created earlier for the task, found by its body marker."""
        args = ["issue", "list", "--state", "open", "--limit", "500", "--json", "number,url,body"]
        if self.config.labels:
            args += ["--label", self.config.labels[0]]
        marker = task_marker(task_id)
        for item in self._json(args):
            if marker in (item.get("body") or ""):
                return Ref(number=int(item["number"]), url=item["url"])
        return None

    def find_open_pr(self, branch: str, base: str | None = None) -> Ref | None:
        """The open PR from `branch` (into `base`, or into any branch when base is None)."""
        args = ["pr", "list", "--head", branch, "--state", "open", "--json", "number,url"]
        if base is not None:
            args += ["--base", base]
        items = self._json(args)
        if items:
            return Ref(number=int(items[0]["number"]), url=items[0]["url"])
        return None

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

    def mark_ready(self, number: int) -> None:
        """Take a PR out of draft. Merging stays with a human."""
        self._gh(["pr", "ready", str(number)])


def _ref(stdout: str) -> Ref:
    lines = [line.strip() for line in stdout.strip().splitlines() if line.strip()]
    for line in reversed(lines):
        match = URL_NUMBER_RE.search(line)
        if match:
            return Ref(number=int(match.group(1)), url=line)
    raise GitHubError(f"could not find an issue/PR URL in gh output: {stdout.strip()[:200]}")


def task_marker(task_id: str) -> str:
    return f"<!-- ccorch:task={task_id} -->"


def issue_body(task: Task, goal: str = "") -> str:
    lines = [task_marker(task.id)]
    if goal:
        lines += [f"**Goal:** {goal}", ""]
    lines += ["## Task", "", task.prompt]
    if task.acceptance:
        lines += ["", "## Acceptance criteria", ""] + [f"- [ ] {item}" for item in task.acceptance]
    if task.depends_on:
        lines += ["", f"Depends on: {', '.join(f'`{d}`' for d in task.depends_on)}"]
    lines += ["", f"_Task `{task.id}` created by claude-code-orchestrator._"]
    return "\n".join(lines)


def pr_body(
    task: Task,
    summary: str,
    issue_number: int | None,
    dependency_prs: Sequence[int] = (),
    stacked_on: str | None = None,
) -> str:
    lines = [task_marker(task.id)]
    if issue_number:
        lines += [f"Closes #{issue_number}", ""]
    if dependency_prs:
        deps = ", ".join(f"#{n}" for n in dependency_prs)
        if stacked_on:
            lines += [
                f"Builds on {deps}. This PR targets `{stacked_on}`, so its diff shows only this task's "
                f"changes. Merge {deps} first; once that branch is merged and deleted, GitHub moves this "
                "PR to the base branch (otherwise change the base by hand before merging).",
                "",
                "- Merge this PR into the default branch only: `Closes` links do nothing on other branches.",
                f"- If {deps} is squash-merged, this PR may show its commits again or conflict until "
                "it is updated from the base branch.",
                "",
            ]
        else:
            lines += [
                f"Builds on {deps} (merge those first). Until then this PR's diff also contains their changes.",
                "",
            ]
    lines += ["## Summary from the agent", "", summary.strip() or "_No summary._"]
    lines += ["", f"_Task `{task.id}` implemented by a Claude Code agent via claude-code-orchestrator._"]
    return "\n".join(lines)
