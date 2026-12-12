"""Git worktree management: one isolated checkout and branch per task."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from .config import GitConfig
from .proc import CommandError, CommandRunner


class WorktreeError(RuntimeError):
    pass


class WorktreeManager:
    def __init__(self, repo_root: Path, config: GitConfig, runner: CommandRunner):
        self.repo_root = Path(repo_root).resolve()
        self.config = config
        self.runner = runner

    # -- naming -------------------------------------------------------------
    def branch_for(self, task_id: str) -> str:
        return f"{self.config.branch_prefix}{task_id}"

    def path_for(self, task_id: str) -> Path:
        return self.repo_root / self.config.worktree_dir / task_id

    # -- git helpers --------------------------------------------------------
    def _git(self, args: Sequence[str], cwd: Path | None = None, check: bool = True):
        result = self.runner.run(["git", *args], cwd=cwd or self.repo_root)
        if check:
            try:
                result.check()
            except CommandError as exc:
                raise WorktreeError(str(exc)) from exc
        return result

    def ensure_ignored(self) -> None:
        """Keep harness files out of `git status` without touching the tracked .gitignore."""
        git_dir = Path(self._git(["rev-parse", "--git-common-dir"]).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = self.repo_root / git_dir
        exclude = git_dir / "info" / "exclude"
        entry = "/" + self.config.worktree_dir.split("/")[0].strip("/") + "/"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if entry not in existing.splitlines():
            with exclude.open("a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(entry + "\n")

    # -- lifecycle ----------------------------------------------------------
    def create(self, task_id: str, merge_branches: Sequence[str] = ()) -> Path:
        """Create (or reuse) the task's worktree on a fresh branch from the base branch.

        Branches of tasks this one depends on are merged in, so dependent work builds on them.
        """
        path = self.path_for(task_id)
        branch = self.branch_for(task_id)
        if path.exists():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git(["worktree", "add", "-B", branch, str(path), self.config.base_branch])
        for other in merge_branches:
            result = self._git(["merge", "--no-ff", "--no-edit", other], cwd=path, check=False)
            if not result.ok:
                self._git(["merge", "--abort"], cwd=path, check=False)
                self.remove(task_id)
                raise WorktreeError(f"could not merge {other} into {branch}: {result.stdout}{result.stderr}")
        return path

    def has_changes(self, path: Path) -> bool:
        return bool(self._git(["status", "--porcelain"], cwd=path).stdout.strip())

    def commit_all(self, path: Path, message: str) -> str | None:
        """Stage and commit everything; returns the new commit sha, or None if nothing changed."""
        if not self.has_changes(path):
            return None
        self._git(["add", "-A"], cwd=path)
        self._git(["commit", "-q", "-m", message], cwd=path)
        return self._git(["rev-parse", "HEAD"], cwd=path).stdout.strip()

    def commits_ahead(self, path: Path) -> int:
        out = self._git(["rev-list", "--count", f"{self.config.base_branch}..HEAD"], cwd=path).stdout
        return int(out.strip() or 0)

    def diff(self, path: Path) -> str:
        """Diff of the task branch against the base branch (what a PR would show)."""
        return self._git(["diff", f"{self.config.base_branch}...HEAD"], cwd=path).stdout

    def push(self, path: Path, task_id: str) -> None:
        self._git(["push", "-u", self.config.remote, self.branch_for(task_id)], cwd=path)

    def remove(self, task_id: str) -> None:
        path = self.path_for(task_id)
        if path.exists():
            self._git(["worktree", "remove", "--force", str(path)])
