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
