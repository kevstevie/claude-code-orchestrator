import sys
from pathlib import Path

import pytest

from ccorch.cli import main
from ccorch.state import StateStore, TaskStatus, run_lock

from conftest import git

FAKE = (
    "import json, sys, pathlib\n"
    "prompt = sys.stdin.read()\n"
    "tid = [l.split(': ',1)[1] for l in prompt.splitlines() if l.startswith('Task ID: ')][0]\n"
    "pathlib.Path(tid + '.txt').write_text(tid)\n"
    "print(json.dumps({'type':'result','is_error':False,'result':'done '+tid,"
    "'session_id':'s','total_cost_usd':0.1,'num_turns':1}))\n"
)


@pytest.fixture
def ran(repo, monkeypatch, capsys):
    """Two independent tasks run to success with a fake claude; returns (config, plan)."""
    fake = repo.parent / "fake_claude.py"
    fake.write_text(FAKE)
    config = repo.parent / "orchestrator.toml"
    config.write_text(f'[agent]\ncommand = ["{sys.executable}", "{fake}"]\n[review]\nenabled = false\n')
    plan = repo.parent / "plan.toml"
    plan.write_text('goal = "g"\n[[tasks]]\nid = "a"\ntitle = "A"\nprompt = "p"\n'
                    '[[tasks]]\nid = "b"\ntitle = "B"\nprompt = "p"\n')
    monkeypatch.chdir(repo)
    assert main(["-c", str(config), "run", str(plan)]) == 0
    capsys.readouterr()
    return config, plan


def tree(repo, task_id):
    return repo / ".ccorch" / "worktrees" / task_id


def store(repo):
    return StateStore(repo / ".ccorch" / "state.json")


def test_clean_removes_succeeded_worktrees_and_keeps_branches(repo, ran, capsys):
    config, _ = ran
    assert tree(repo, "a").exists() and tree(repo, "b").exists()
    assert main(["-c", str(config), "clean"]) == 0
    out = capsys.readouterr().out
    assert "removed a" in out and "removed 2 worktree(s)" in out
    assert not tree(repo, "a").exists() and not tree(repo, "b").exists()
    assert "a.txt" in git(repo, "ls-tree", "-r", "--name-only", "ccorch/a")
    assert ".ccorch/worktrees/a" not in git(repo, "worktree", "list")
    assert store(repo).get("a").worktree is None


def test_dry_run_changes_nothing(repo, ran, capsys):
    config, _ = ran
    assert main(["-c", str(config), "clean", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would remove a" in out and "would remove 2 worktree(s)" in out
    assert tree(repo, "a").exists()


def test_unfinished_tasks_need_all(repo, ran, capsys):
    config, _ = ran
    store(repo).update("b", status=TaskStatus.NEEDS_HUMAN)
    assert main(["-c", str(config), "clean"]) == 0
    assert "kept b" in capsys.readouterr().out and tree(repo, "b").exists()
    assert main(["-c", str(config), "clean", "--all"]) == 0
    assert not tree(repo, "b").exists()


def test_uncommitted_changes_need_force(repo, ran, capsys):
    config, _ = ran
    (tree(repo, "a") / "draft.txt").write_text("work in progress")
    assert main(["-c", str(config), "clean", "a"]) == 0
    assert "uncommitted changes" in capsys.readouterr().out and tree(repo, "a").exists()
    assert main(["-c", str(config), "clean", "a", "--force"]) == 0
    assert not tree(repo, "a").exists() and tree(repo, "b").exists()


def test_refuses_while_a_run_holds_the_lock(repo, ran, capsys):
    config, _ = ran
    with run_lock(repo / ".ccorch"):
        assert main(["-c", str(config), "clean"]) == 2
    assert "another ccorch run" in capsys.readouterr().err
    assert tree(repo, "a").exists()


def test_unknown_task_and_no_runs(repo, ran, tmp_path, capsys, monkeypatch):
    config, _ = ran
    assert main(["-c", str(config), "clean", "nope"]) == 2
    other = tmp_path / "fresh"
    other.mkdir()
    git(other, "init", "-q")
    monkeypatch.chdir(other)
    assert main(["clean"]) == 0
    assert "no runs yet" in capsys.readouterr().out


def test_a_cleaned_task_can_run_again(repo, ran, capsys):
    config, plan = ran
    store(repo).update("b", status=TaskStatus.NEEDS_HUMAN)
    assert main(["-c", str(config), "clean", "--all"]) == 0
    assert main(["-c", str(config), "run", str(plan), "--only", "b"]) == 0
    assert tree(repo, "b").exists()
    assert store(repo).get("b").status is TaskStatus.SUCCEEDED


def test_detached_head_is_never_removed(repo, ran, capsys):
    config, _ = ran
    wt = tree(repo, "a")
    git(wt, "checkout", "-q", "--detach")
    (wt / "extra.txt").write_text("only on a detached HEAD")
    git(wt, "add", "extra.txt")
    git(wt, "commit", "-q", "-m", "detached work")
    assert main(["-c", str(config), "clean", "a", "--force"]) == 0
    assert "HEAD is not on ccorch/a" in capsys.readouterr().out
    assert wt.exists()


def test_ignored_files_are_reported(repo, ran, capsys):
    config, _ = ran
    wt = tree(repo, "a")
    (wt / ".gitignore").write_text(".env\n")
    git(wt, "add", ".gitignore")
    git(wt, "commit", "-q", "-m", "ignore env")
    (wt / ".env").write_text("SECRET=1")
    assert main(["-c", str(config), "clean", "a", "--dry-run"]) == 0
    assert "git-ignored files go with it: .env" in capsys.readouterr().out
    assert main(["-c", str(config), "clean", "a"]) == 0
    assert "git-ignored files go with it: .env" in capsys.readouterr().out
    assert not wt.exists()


def test_a_directory_that_is_not_a_worktree_is_kept_and_the_rest_continues(repo, ran, capsys):
    config, _ = ran
    git(repo, "worktree", "remove", "--force", str(tree(repo, "a")))
    tree(repo, "a").mkdir()
    (tree(repo, "a") / "notes.txt").write_text("mine")
    assert main(["-c", str(config), "clean", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "kept a" in out and "not a git worktree" in out and "would remove b" in out
    assert main(["-c", str(config), "clean"]) == 0
    assert (tree(repo, "a") / "notes.txt").exists() and not tree(repo, "b").exists()


def test_locked_worktree_is_kept(repo, ran, capsys):
    config, _ = ran
    git(repo, "worktree", "lock", str(tree(repo, "a")))
    assert main(["-c", str(config), "clean"]) == 0
    out = capsys.readouterr().out
    assert "locked" in out and tree(repo, "a").exists() and not tree(repo, "b").exists()


def test_git_failure_on_one_task_does_not_stop_the_others(repo, ran, capsys, monkeypatch):
    from ccorch.worktree import WorktreeError, WorktreeManager

    config, _ = ran
    original = WorktreeManager.remove

    def flaky(self, task_id, force=True):
        if task_id == "a":
            raise WorktreeError("simulated failure")
        return original(self, task_id, force)

    monkeypatch.setattr(WorktreeManager, "remove", flaky)
    assert main(["-c", str(config), "clean"]) == 1
    captured = capsys.readouterr()
    assert "failed a: simulated failure" in captured.err and "failed 1" in captured.out
    assert not tree(repo, "b").exists()


def test_worktree_deleted_by_hand_is_forgotten(repo, ran, capsys):
    import shutil

    config, _ = ran
    shutil.rmtree(tree(repo, "a"))
    assert main(["-c", str(config), "clean", "a"]) == 0
    assert "already gone" in capsys.readouterr().out
    assert store(repo).get("a").worktree is None
    assert ".ccorch/worktrees/a" not in git(repo, "worktree", "list")


def test_dependent_runs_after_its_dependency_was_cleaned(repo, ran, capsys):
    config, plan = ran
    assert main(["-c", str(config), "clean"]) == 0
    plan.write_text(plan.read_text() + '[[tasks]]\nid = "c"\ntitle = "C"\nprompt = "p"\ndepends_on = ["a"]\n')
    assert main(["-c", str(config), "run", str(plan)]) == 0
    files = git(repo, "ls-tree", "-r", "--name-only", "ccorch/c")
    assert "a.txt" in files and "c.txt" in files


def test_pending_task_with_a_commit_resumes_after_clean(repo, ran, capsys):
    config, plan = ran
    store(repo).update("b", status=TaskStatus.PENDING)  # e.g. stopped by the run budget
    assert main(["-c", str(config), "clean", "--all"]) == 0
    assert main(["-c", str(config), "run", str(plan)]) == 0
    assert "agent work already committed" in capsys.readouterr().out
