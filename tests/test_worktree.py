import pytest

from ccorch.config import GitConfig
from ccorch.proc import SubprocessRunner
from ccorch.worktree import WorktreeError, WorktreeManager

from conftest import git


@pytest.fixture
def manager(repo):
    m = WorktreeManager(repo, GitConfig(), SubprocessRunner())
    m.ensure_ignored()
    return m


def test_create_commit_and_diff(manager, repo):
    path = manager.create("add-file")
    assert path == repo / ".ccorch" / "worktrees" / "add-file"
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


def test_dependency_branches_are_merged(manager):
    dep = manager.create("dep")
    (dep / "dep.txt").write_text("dep\n")
    manager.commit_all(dep, "dep work")
    child = manager.create("child", merge_branches=[manager.branch_for("dep")])
    assert (child / "dep.txt").read_text() == "dep\n"


def test_conflicting_dependencies_raise(manager):
    for name in ("a", "b"):
        path = manager.create(name)
        (path / "README.md").write_text(f"{name}\n")
        manager.commit_all(path, name)
    with pytest.raises(WorktreeError, match="could not merge"):
        manager.create("c", merge_branches=[manager.branch_for("a"), manager.branch_for("b")])
    # a failed create leaves nothing behind that a retry would silently reuse
    assert not manager.path_for("c").exists()


def test_ensure_ignored_is_idempotent(manager, repo):
    manager.ensure_ignored()
    exclude = (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert exclude.count("/.ccorch/") == 1


def test_remove(manager):
    path = manager.create("gone")
    manager.remove("gone")
    assert not path.exists()
    manager.remove("gone")  # no-op the second time
