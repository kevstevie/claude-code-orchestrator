"""Git worktree management: one isolated checkout and branch per task."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Iterable, Sequence

from .config import GitConfig
from .proc import CommandError, CommandRunner

START_REF_PREFIX = "refs/ccorch/start/"


class WorktreeError(RuntimeError):
    pass


class WorktreeManager:
    """Creates and inspects per-task worktrees.

    When a task's worktree is created, the commit it starts from (the base branch plus any merged
    dependency branches) is recorded under refs/ccorch/start/<task-id>. Diffs and commit counts are
    measured from that point, so a task is only credited with its own work.
    """

    def __init__(self, repo_root: Path, config: GitConfig, runner: CommandRunner):
        self.repo_root = Path(repo_root).resolve()
        self.config = config
        self.runner = runner
        # worktree, branch and config bookkeeping in the shared .git directory is not safe to
        # run concurrently, so those operations are serialized.
        self._lock = threading.RLock()

    # -- naming -------------------------------------------------------------
    def branch_for(self, task_id: str) -> str:
        return f"{self.config.branch_prefix}{task_id}"

    def path_for(self, task_id: str) -> Path:
        return (self.repo_root / self.config.worktree_dir / task_id).resolve()

    def _start_ref(self, task_id: str) -> str:
        return f"{START_REF_PREFIX}{task_id}"

    # -- git helpers --------------------------------------------------------
    def _git(self, args: Sequence[str], cwd: Path | None = None, check: bool = True):
        result = self.runner.run(["git", *args], cwd=cwd or self.repo_root)
        if check:
            try:
                result.check()
            except CommandError as exc:
                raise WorktreeError(str(exc)) from exc
        return result

    def _ref_exists(self, ref: str) -> bool:
        return self._git(["rev-parse", "--verify", "--quiet", ref], check=False).ok

    def ensure_ignored(self, extra_dirs: Iterable[str] = ()) -> None:
        """Keep harness directories out of `git status` without touching the tracked .gitignore."""
        toplevel = Path(self._git(["rev-parse", "--show-toplevel"]).stdout.strip()).resolve()
        git_dir = Path(self._git(["rev-parse", "--git-common-dir"]).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = self.repo_root / git_dir
        entries = []
        for directory in (self.config.worktree_dir, *extra_dirs):
            try:
                relative = (self.repo_root / directory).resolve().relative_to(toplevel)
            except ValueError:
                continue  # outside the repository: nothing to ignore
            if relative.parts:
                entries.append("/" + relative.as_posix() + "/")
        exclude = git_dir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        missing = [e for e in entries if e not in existing.splitlines()]
        if missing:
            with exclude.open("a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write("".join(e + "\n" for e in missing))

    def _is_task_worktree(self, path: Path, task_id: str) -> bool:
        top = self._git(["rev-parse", "--show-toplevel"], cwd=path, check=False)
        if not top.ok or Path(top.stdout.strip()).resolve() != path:
            return False
        branch = self._git(["branch", "--show-current"], cwd=path, check=False).stdout.strip()
        return branch == self.branch_for(task_id)

    # -- lifecycle ----------------------------------------------------------
    def create(self, task_id: str, merge_branches: Sequence[str] = ()) -> Path:
        """Return the task's worktree, creating it if needed.

        A new task branch starts from the base branch with `merge_branches` (the branches of the
        tasks it depends on) merged in. An existing task branch is checked out as it is, so work
        from an earlier attempt is never thrown away.
        """
        path = self.path_for(task_id)
        branch = self.branch_for(task_id)
        with self._lock:
            if path.exists():
                if self._is_task_worktree(path, task_id):
                    return path
                raise WorktreeError(
                    f"{path} exists but is not the worktree of branch {branch}; move or delete it"
                )
            self._git(["worktree", "prune"])
            path.parent.mkdir(parents=True, exist_ok=True)
            if self._ref_exists(f"refs/heads/{branch}"):
                self._git(["worktree", "add", str(path), branch])
                if not self._ref_exists(self._start_ref(task_id)):
                    base = self._git(["merge-base", self.config.base_branch, branch]).stdout.strip()
                    self._git(["update-ref", self._start_ref(task_id), base])
                return path
            self._git(["worktree", "add", "-b", branch, str(path), self.config.base_branch])
            for other in merge_branches:
                result = self._git(["merge", "--no-ff", "--no-edit", other], cwd=path, check=False)
                if not result.ok:
                    detail = (result.stderr or result.stdout).strip()
                    self._git(["merge", "--abort"], cwd=path, check=False)
                    self._discard(task_id)
                    raise WorktreeError(f"could not merge {other} into {branch}: {detail}")
            start = self._git(["rev-parse", "HEAD"], cwd=path).stdout.strip()
            self._git(["update-ref", self._start_ref(task_id), start])
            return path

    def _discard(self, task_id: str) -> None:
        """Remove a half-created worktree together with its branch and start ref."""
        self._git(["worktree", "remove", "--force", str(self.path_for(task_id))], check=False)
        self._git(["branch", "-D", self.branch_for(task_id)], check=False)
        self._git(["update-ref", "-d", self._start_ref(task_id)], check=False)

    def start_commit(self, task_id: str) -> str:
        return self._git(["rev-parse", self._start_ref(task_id)]).stdout.strip()

    def has_changes(self, path: Path) -> bool:
        return bool(self._git(["status", "--porcelain"], cwd=path).stdout.strip())

    def discard_uncommitted(self, path: Path) -> bool:
        """Drop uncommitted edits (e.g. left by an agent that crashed). Returns True if any existed."""
        if not self.has_changes(path):
            return False
        self._git(["merge", "--abort"], cwd=path, check=False)
        self._git(["reset", "-q", "--hard", "HEAD"], cwd=path)
        self._git(["clean", "-q", "-fd"], cwd=path)
        return True

    def head(self, path: Path) -> str:
        return self._git(["rev-parse", "HEAD"], cwd=path).stdout.strip()

    def commit_all(self, path: Path, message: str) -> str | None:
        """Stage and commit everything; returns the new commit sha, or None if nothing changed."""
        if not self.has_changes(path):
            return None
        self._git(["add", "-A"], cwd=path)
        self._git(["commit", "-q", "-m", message], cwd=path)
        return self._git(["rev-parse", "HEAD"], cwd=path).stdout.strip()

    def commits_ahead(self, path: Path) -> int:
        """Commits the task made itself (merged dependency work is not counted)."""
        start = self.start_commit(Path(path).name)
        out = self._git(["rev-list", "--count", f"{start}..HEAD"], cwd=path).stdout
        return int(out.strip() or 0)

    def diff(self, path: Path) -> str:
        """The task's own changes: from its start commit to its current HEAD."""
        start = self.start_commit(Path(path).name)
        return self._git(["diff", f"{start}..HEAD"], cwd=path).stdout

    def push(self, path: Path, task_id: str) -> None:
        with self._lock:  # `push -u` writes .git/config
            self._git(["push", "-u", self.config.remote, self.branch_for(task_id)], cwd=path)

    def remove(self, task_id: str) -> None:
        """Remove the worktree directory; the branch and its commits are kept."""
        with self._lock:
            path = self.path_for(task_id)
            if path.exists():
                self._git(["worktree", "remove", "--force", str(path)])
            self._git(["worktree", "prune"])
