"""Git worktree management: one isolated checkout and branch per task."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Iterable, Sequence

from .config import GitConfig
from .proc import CommandError, CommandRunner

START_REF_PREFIX = "refs/ccorch/start/"
FETCH_TIMEOUT_SECONDS = 60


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
    def _git(self, args: Sequence[str], cwd: Path | None = None, check: bool = True, **run_options):
        result = self.runner.run(["git", *args], cwd=cwd or self.repo_root, **run_options)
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
    def create(
        self,
        task_id: str,
        merge_branches: Sequence[str] = (),
        *,
        restore_from_remote: bool = False,
        start_commit: str | None = None,
    ) -> Path:
        """Return the task's worktree, creating it if needed.

        A new task branch starts from the base branch with `merge_branches` (the branches of the
        tasks it depends on) merged in. An existing task branch is checked out as it is, so work
        from an earlier attempt is never thrown away. With `restore_from_remote`, a task branch
        that only the remote still has (for example after the local branch was deleted) is
        restored from there. `start_commit` is where an earlier attempt's branch started; it keeps
        the task's own diff correct when the start ref has to be recreated.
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
            local = self._ref_exists(f"refs/heads/{branch}")
            remote_ref = None
            if not local and restore_from_remote:
                remote_ref = self._fetch_remote_branch(branch)
            if local or remote_ref:
                if local:
                    self._git(["worktree", "add", str(path), branch])
                else:
                    self._git(["worktree", "add", "--track", "-b", branch, str(path), remote_ref])
                if not self._ref_exists(self._start_ref(task_id)):
                    self._git(["update-ref", self._start_ref(task_id), self._recover_start(branch, start_commit)])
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

    def _recover_start(self, branch: str, start_commit: str | None) -> str:
        """The start point of an existing branch whose start ref is gone."""
        if start_commit and self._git(
            ["merge-base", "--is-ancestor", start_commit, branch], check=False
        ).ok:
            return start_commit
        # best effort: without a recorded start, merged dependency work counts as the task's own
        return self._git(["merge-base", self.config.base_branch, branch]).stdout.strip()

    def _fetch_remote_branch(self, branch: str) -> str | None:
        """Fetch the task branch from the remote; return its remote-tracking ref, or None when the
        remote does not have it. Any other failure (offline, auth) raises instead of silently
        starting over, because a fresh branch could not be pushed over the remote one later."""
        remote = self.config.remote
        if not self._git(["remote", "get-url", remote], check=False).ok:
            return None  # no remote configured: nothing to restore from
        tracking = f"refs/remotes/{remote}/{branch}"
        fetched = self._git(
            ["fetch", "--quiet", "--no-tags", remote, f"+refs/heads/{branch}:{tracking}"],
            check=False,
            timeout=FETCH_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if fetched.ok:
            return tracking
        detail = (fetched.stderr or fetched.stdout).strip()
        if "couldn't find remote ref" in detail.lower():
            return None
        raise WorktreeError(f"could not fetch {branch} from {remote}: {detail or 'no output'}")

    def _discard(self, task_id: str) -> None:
        """Remove a half-created worktree together with its branch and start ref."""
        self._git(["worktree", "remove", "--force", str(self.path_for(task_id))], check=False)
        self._git(["branch", "-D", self.branch_for(task_id)], check=False)
        self._git(["update-ref", "-d", self._start_ref(task_id)], check=False)

    def start_commit(self, task_id: str) -> str:
        return self._git(["rev-parse", self._start_ref(task_id)]).stdout.strip()

    def has_changes(self, path: Path) -> bool:
        return bool(self._git(["status", "--porcelain"], cwd=path).stdout.strip())

    def changed_paths(self, path: Path) -> list[str]:
        """Paths with uncommitted changes, untracked files included (ignored files are not)."""
        out = self._git(["status", "--porcelain", "-z", "--untracked-files=all"], cwd=path).stdout
        entries = [e for e in out.split("\0") if e]
        paths, skip = [], False
        for entry in entries:
            if skip:  # second path of a rename/copy entry
                skip = False
                continue
            paths.append(entry[3:])
            skip = entry[0] in "RC"
        return paths

    def untracked(self, path: Path) -> set[str]:
        out = self._git(["ls-files", "-z", "--others", "--exclude-standard"], cwd=path).stdout
        return {p for p in out.split("\0") if p}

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

    def remove(self, task_id: str, force: bool = True) -> None:
        """Remove the worktree directory; the branch and its commits are kept.

        Without `force`, git itself refuses a worktree with uncommitted changes.
        """
        with self._lock:
            path = self.path_for(task_id)
            if path.exists():
                self._git(["worktree", "remove", *(["--force"] if force else []), str(path)])
            self._git(["worktree", "prune"])

    def prune(self) -> None:
        with self._lock:
            self._git(["worktree", "prune"])

    def removal_blocker(self, task_id: str) -> str | None:
        """Why removing this task's worktree could lose work that is not on its branch (None if safe)."""
        path = self.path_for(task_id)
        registered = self._registered_worktrees()
        if path not in registered:
            return "not a git worktree created by ccorch; remove it by hand"
        if registered[path].get("locked") is not None:
            return "locked with `git worktree lock`"
        if not self._is_task_worktree(path, task_id):
            return (f"HEAD is not on {self.branch_for(task_id)} (a detached HEAD, another branch or a "
                    "rebase in progress); commits there could be lost, so sort it out by hand")
        return None

    def ignored_files(self, task_id: str) -> list[str]:
        """Git-ignored files and folders in the task's worktree (removed along with it)."""
        out = self._git(
            ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
            cwd=self.path_for(task_id), check=False,
        ).stdout
        return sorted(p.rstrip("/") for p in out.split("\0") if p)

    def _registered_worktrees(self) -> dict[Path, dict[str, str]]:
        out = self._git(["worktree", "list", "--porcelain"]).stdout
        result: dict[Path, dict[str, str]] = {}
        current: dict[str, str] | None = None
        for line in out.splitlines():
            if line.startswith("worktree "):
                current = {}
                result[Path(line.removeprefix("worktree ")).resolve()] = current
            elif current is not None and line:
                key, _, value = line.partition(" ")
                current[key] = value
        return result
