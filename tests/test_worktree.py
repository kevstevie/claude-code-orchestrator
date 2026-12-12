import shutil

import pytest

from ccorch.config import GitConfig
from ccorch.proc import SubprocessRunner
from ccorch.worktree import WorktreeError, WorktreeManager

from conftest import git


@pytest.fixture
def manager(repo):
    m = WorktreeManager(repo, GitConfig(), SubprocessRunner())
    m.ensure_ignored(extra_dirs=[".ccorch"])
    return m


def commit_file(manager, path, name, text="x\n"):
    (path / name).write_text(text)
    return manager.commit_all(path, f"add {name}")


def test_create_commit_and_diff(manager, repo):
    path = manager.create("add-file")
    assert path == (repo / ".ccorch" / "worktrees" / "add-file").resolve()
    assert git(path, "branch", "--show-current").strip() == "ccorch/add-file"
    assert manager.commit_all(path, "nothing") is None

    (path / "new.txt").write_text("content\n")
    assert manager.has_changes(path)
    sha = manager.commit_all(path, "feat: add file")
    assert sha and len(sha) == 40
    assert manager.commits_ahead(path) == 1
    assert "+content" in manager.diff(path)
    # harness directory never shows up in the main checkout
    assert git(repo, "status", "--porcelain") == ""


def test_create_is_idempotent(manager):
    first = manager.create("t")
    (first / "x.txt").write_text("x")
    assert manager.create("t") == first
    assert (first / "x.txt").exists()


def test_dependency_work_is_merged_but_not_credited(manager):
    dep = manager.create("dep")
    commit_file(manager, dep, "dep.txt", "dep\n")
    child = manager.create("child", merge_branches=[manager.branch_for("dep")])
    assert (child / "dep.txt").read_text() == "dep\n"
    # the child has done nothing itself yet
    assert manager.commits_ahead(child) == 0
    assert manager.diff(child) == ""
    commit_file(manager, child, "child.txt")
    assert manager.commits_ahead(child) == 1
    assert "child.txt" in manager.diff(child) and "dep.txt" not in manager.diff(child)


def test_conflicting_dependencies_raise_and_leave_nothing_behind(manager, repo):
    for name in ("a", "b"):
        path = manager.create(name)
        commit_file(manager, path, "README.md", f"{name}\n")
    with pytest.raises(WorktreeError, match="could not merge"):
        manager.create("c", merge_branches=[manager.branch_for("a"), manager.branch_for("b")])
    assert not manager.path_for("c").exists()
    assert "ccorch/c" not in git(repo, "branch", "--list", "ccorch/c")


def test_recreating_keeps_committed_work(manager):
    path = manager.create("keep")
    commit_file(manager, path, "work.txt")
    manager.remove("keep")
    assert not path.exists()
    again = manager.create("keep")
    assert (again / "work.txt").exists()
    assert manager.commits_ahead(again) == 1


def test_leftover_plain_directory_is_rejected(manager, repo):
    path = manager.path_for("stray")
    path.mkdir(parents=True)
    (path / "junk.txt").write_text("junk")
    with pytest.raises(WorktreeError, match="not the worktree"):
        manager.create("stray")
    # nothing was committed to the main branch
    assert git(repo, "log", "--format=%s", "-1").strip() == "init"


def test_worktree_deleted_by_hand_is_recreated(manager):
    path = manager.create("gone")
    commit_file(manager, path, "a.txt")
    shutil.rmtree(path)
    again = manager.create("gone")
    assert (again / "a.txt").exists()


def test_push_to_bare_remote(manager, repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    path = manager.create("pushed")
    commit_file(manager, path, "p.txt")
    manager.push(path, "pushed")
    assert "ccorch/pushed" in git(bare, "branch")


def test_ensure_ignored_entries(repo):
    outside = repo.parent / "elsewhere"
    m = WorktreeManager(repo, GitConfig(worktree_dir=str(outside)), SubprocessRunner())
    m.ensure_ignored(extra_dirs=["state/dir", ".ccorch"])
    m.ensure_ignored(extra_dirs=["state/dir"])
    lines = (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert lines.count("/state/dir/") == 1
    assert "/.ccorch/" in lines
    assert not any("elsewhere" in line or line.startswith("//") for line in lines)


def test_remove_is_a_no_op_when_missing(manager):
    manager.remove("never-created")


def test_branch_deleted_locally_is_restored_from_the_remote(manager, repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    path = manager.create("t")
    commit_file(manager, path, "work.txt", "pushed work\n")
    manager.push(path, "t")
    pushed = manager.head(path)

    manager.remove("t")
    git(repo, "branch", "-D", "ccorch/t")
    git(repo, "update-ref", "-d", "refs/ccorch/start/t")

    # without restore_from_remote a deleted branch starts fresh, as before
    fresh = manager.create("t")
    assert manager.commits_ahead(fresh) == 0
    manager.remove("t")
    git(repo, "branch", "-D", "ccorch/t")
    git(repo, "update-ref", "-d", "refs/ccorch/start/t")

    restored = manager.create("t", restore_from_remote=True)
    assert manager.head(restored) == pushed
    assert (restored / "work.txt").read_text() == "pushed work\n"
    assert manager.commits_ahead(restored) == 1
    # pushing again is a plain fast-forward of the same branch
    commit_file(manager, restored, "more.txt")
    manager.push(restored, "t")
    assert git(bare, "rev-parse", "ccorch/t").strip() == manager.head(restored)


def test_new_branch_when_the_remote_does_not_have_it(manager, repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    path = manager.create("fresh", restore_from_remote=True)
    assert manager.commits_ahead(path) == 0


def test_restore_keeps_the_recorded_start_of_a_dependent_task(manager, repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    dep = manager.create("dep")
    commit_file(manager, dep, "dep.txt")
    child = manager.create("child", merge_branches=["ccorch/dep"])
    start = manager.start_commit("child")
    commit_file(manager, child, "child.txt")
    manager.push(child, "child")

    manager.remove("child")
    git(repo, "branch", "-D", "ccorch/child")
    git(repo, "update-ref", "-d", "refs/ccorch/start/child")
    restored = manager.create("child", restore_from_remote=True, start_commit=start)
    assert manager.commits_ahead(restored) == 1
    diff = manager.diff(restored)
    assert "child.txt" in diff and "dep.txt" not in diff


def test_unreachable_remote_is_an_error_not_a_fresh_start(manager, repo, tmp_path):
    git(repo, "remote", "add", "origin", str(tmp_path / "missing.git"))
    with pytest.raises(WorktreeError, match="could not fetch"):
        manager.create("t", restore_from_remote=True)
    assert not manager.path_for("t").exists()
