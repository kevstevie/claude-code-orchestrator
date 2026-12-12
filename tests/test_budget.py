import json
from pathlib import Path

import pytest

from ccorch.agent import ClaudeAgent
from ccorch.cli import main
from ccorch.config import ConfigError, config_from_dict
from ccorch.orchestrator import Orchestrator, state_path
from ccorch.proc import SubprocessRunner
from ccorch.review import Reviewer
from ccorch.state import StateStore, TaskStatus
from ccorch.tasks import Plan
from ccorch.worktree import WorktreeManager

from fakes import FakeClaude

# every fake claude run costs $0.01


def approve_or_work(task_id, prompt, cwd, args):
    if prompt.startswith("You are reviewing"):
        return '```json\n{"approved": true, "summary": "ok", "comments": []}\n```'
    Path(cwd, f"{task_id}.txt").write_text(task_id)
    return f"did {task_id}"


def build(repo, budget, review=False, ids=("a", "b", "c")):
    config = config_from_dict({
        "max_parallel": 1,
        **({"max_total_cost_usd": budget} if budget is not None else {}),
        "review": {"enabled": review},
    })
    plan = Plan.from_dict({"goal": "g", "tasks": [{"id": i, "title": i, "prompt": f"do {i}"} for i in ids]})
    fake = FakeClaude(SubprocessRunner(), approve_or_work)
    agent = ClaudeAgent(config.agent, fake)
    logs = []
    orch = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=agent,
        worktrees=WorktreeManager(repo, config.git, fake),
        reviewer=Reviewer(config.review, agent) if review else None,
        log=logs.append,
    )
    return orch, fake, logs


def test_config_validation():
    assert config_from_dict({}).max_total_cost_usd is None
    assert config_from_dict({"max_total_cost_usd": 5}).max_total_cost_usd == 5
    with pytest.raises(ConfigError):
        config_from_dict({"max_total_cost_usd": 0})
    with pytest.raises(ConfigError):
        config_from_dict({"max_total_cost_usd": "5"})


def test_no_new_tasks_start_once_the_budget_is_spent(repo):
    orch, fake, logs = build(repo, budget=0.015)
    summary = orch.run()
    assert summary.succeeded == ["a", "b"]
    assert summary.not_run == ["c"] and summary.budget_reached and not summary.ok
    assert summary.run_cost_usd == pytest.approx(0.02)
    assert orch.state.get("c").status is TaskStatus.PENDING
    assert len(fake.claude_calls) == 2
    assert sum("budget reached" in m for m in logs) == 1


def test_a_task_stops_before_its_next_paid_step_and_resumes_later(repo):
    orch, fake, _ = build(repo, budget=0.01, review=True, ids=("a",))
    summary = orch.run()
    state = orch.state.get("a")
    assert state.status is TaskStatus.PENDING and "before the review" in state.error
    assert state.commit and summary.not_run == ["a"]
    assert len(fake.claude_calls) == 1

    # a new run has a new budget and resumes after the committed work without paying for it again
    orch2, fake2, _ = build(repo, budget=0.01, review=True, ids=("a",))
    assert orch2.run().ok
    assert [c["prompt"].split("\n")[0][:20] for c in fake2.claude_calls] == ["You are reviewing th"]
    assert orch2.state.get("a").error is None


def test_budget_counts_only_this_run(repo):
    orch, _, _ = build(repo, budget=None, ids=("a",))
    assert orch.run().ok
    orch2, fake2, _ = build(repo, budget=0.015, ids=("a", "b"))
    summary = orch2.run()
    assert summary.succeeded == ["a", "b"]
    assert summary.run_cost_usd == pytest.approx(0.01)
    assert summary.cost_usd == pytest.approx(0.02)
    assert not summary.budget_reached


def test_without_a_budget_nothing_changes(repo):
    orch, fake, _ = build(repo, budget=None)
    summary = orch.run()
    assert summary.ok and not summary.budget_reached and len(fake.claude_calls) == 3


def test_cli_reports_the_budget(repo, monkeypatch, capsys):
    import sys

    fake = Path(repo.parent / "fake_claude.py")
    fake.write_text(
        "import json, sys, pathlib\n"
        "prompt = sys.stdin.read()\n"
        "tid = [l.split(': ',1)[1] for l in prompt.splitlines() if l.startswith('Task ID: ')][0]\n"
        "pathlib.Path(tid + '.txt').write_text(tid)\n"
        "print(json.dumps({'type':'result','is_error':False,'result':'done',"
        "'session_id':'s','total_cost_usd':1.0,'num_turns':1}))\n"
    )
    config = repo.parent / "orchestrator.toml"
    config.write_text(
        f'max_parallel = 1\nmax_total_cost_usd = 1.0\n[agent]\ncommand = ["{sys.executable}", "{fake}"]\n'
        "[review]\nenabled = false\n"
    )
    plan = repo.parent / "plan.json"
    plan.write_text(json.dumps({"goal": "g", "tasks": [
        {"id": "a", "title": "A", "prompt": "a"}, {"id": "b", "title": "B", "prompt": "b"}]}))
    monkeypatch.chdir(repo)
    assert main(["-c", str(config), "run", str(plan)]) == 1
    out = capsys.readouterr().out
    assert "budget reached" in out and "not finished: b" in out and "this run: $1.00" in out
