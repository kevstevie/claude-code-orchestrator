import json
from pathlib import Path

import pytest

from ccorch.agent import ClaudeAgent, Usage, interpret
from ccorch.cli import format_cache, format_tokens, main
from ccorch.config import AgentConfig, ConfigError, config_from_dict
from ccorch.orchestrator import Orchestrator, state_path
from ccorch.proc import CommandResult, SubprocessRunner
from ccorch.review import Reviewer
from ccorch.runlog import RunRecorder
from ccorch.state import StateStore
from ccorch.tasks import Plan
from ccorch.worktree import WorktreeManager

from fakes import FakeClaude, FakeRunner, claude_json

USAGE = {
    "input_tokens": 100,
    "output_tokens": 50,
    "cache_creation_input_tokens": 300,
    "cache_read_input_tokens": 600,
}


def test_usage_is_read_from_the_result():
    result = interpret(CommandResult(("claude",), 0, claude_json(usage=USAGE), ""))
    assert result.usage == Usage(100, 50, 300, 600)
    assert result.usage.total_input_tokens == 1000
    assert result.usage.cache_hit_ratio == pytest.approx(0.6)


@pytest.mark.parametrize("usage", [None, "lots", [], {"input_tokens": "12", "output_tokens": -3,
                                                         "cache_read_input_tokens": float("nan"),
                                                         "cache_creation_input_tokens": True}])
def test_missing_or_malformed_usage_counts_as_zero(usage):
    extra = {} if usage is None else {"usage": usage}
    result = interpret(CommandResult(("claude",), 0, claude_json(**extra), ""))
    assert result.usage == Usage()
    assert result.usage.cache_hit_ratio is None


def test_usage_adds_up():
    total = Usage(1, 2, 3, 4) + Usage(10, 20, 30, 40)
    assert total == Usage(11, 22, 33, 44)
    assert total.to_dict() == {"input_tokens": 11, "output_tokens": 22,
                               "cache_write_tokens": 33, "cache_read_tokens": 44}


def test_run_log_has_usage_and_start_time(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(usage=USAGE)))
    agent = ClaudeAgent(AgentConfig(), runner, recorder=RunRecorder(tmp_path / "logs"))
    agent.run("hi", tmp_path, label=("t", "worker"))
    data = json.loads(next((tmp_path / "logs" / "t").glob("*.json")).read_text())
    assert data["usage"] == {"input_tokens": 100, "output_tokens": 50,
                             "cache_write_tokens": 300, "cache_read_tokens": 600}
    assert data["started_at"].endswith("+00:00")


def verdict(approved, comments=()):
    return "```json\n" + json.dumps({"approved": approved, "summary": "s", "comments": list(comments)}) + "\n```"


def build(repo, steps, **agent):
    config = config_from_dict({"agent": agent, "review": {"enabled": True, "max_fix_rounds": 1}})
    plan = Plan.from_dict({"goal": "g", "tasks": [{"id": "a", "title": "A", "prompt": "do a"}]})
    calls = iter(steps)
    fake = FakeClaude(SubprocessRunner(), lambda t, p, cwd, a: next(calls)(Path(cwd)), usage=USAGE)
    agent_ = ClaudeAgent(config.agent, fake)
    orch = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=agent_,
        worktrees=WorktreeManager(repo, config.git, fake),
        reviewer=Reviewer(config.review, agent_),
        log=lambda m: None,
    )
    return orch, fake


def write(name):
    def step(cwd):
        (cwd / name).write_text(name)
        return f"wrote {name}"
    return step


def review(approved):
    return lambda cwd: verdict(approved, [] if approved else ["add more"])


def test_tokens_are_summed_over_every_run_of_a_task(repo):
    orch, fake = build(repo, [write("a.txt"), review(False), write("b.txt"), review(True)])
    assert orch.run().ok
    state = orch.state.get("a")
    assert len(fake.claude_calls) == 4
    assert (state.input_tokens, state.output_tokens) == (400, 200)
    assert (state.cache_write_tokens, state.cache_read_tokens) == (1200, 2400)


def test_fix_rounds_resume_the_session_by_default(repo):
    orch, fake = build(repo, [write("a.txt"), review(False), write("b.txt"), review(True)])
    assert orch.run().ok
    fix = fake.claude_calls[2]
    assert "--resume" in fix["args"]
    assert "The task was:" not in fix["prompt"]


def test_resume_sessions_off_starts_fix_rounds_fresh(repo):
    orch, fake = build(repo, [write("a.txt"), review(False), write("b.txt"), review(True)],
                       resume_sessions=False)
    assert orch.run().ok
    fix = fake.claude_calls[2]
    assert "--resume" not in fix["args"]
    assert "The task was:" in fix["prompt"] and "do a" in fix["prompt"]


def test_resume_sessions_must_be_a_bool():
    assert config_from_dict({"agent": {"resume_sessions": False}}).agent.resume_sessions is False
    with pytest.raises(ConfigError):
        config_from_dict({"agent": {"resume_sessions": "no"}})


def test_formatting():
    assert format_cache(Usage()) == ""
    assert format_cache(Usage(100, 0, 300, 600)) == "cache 60%"
    assert format_tokens(Usage(100, 50, 300, 600)) == (
        "input 1,000 tokens (cache read 60%, cache write 300), output 50"
    )


def test_status_shows_cache_and_totals(repo, monkeypatch, capsys):
    orch, _ = build(repo, [write("a.txt"), review(True)])
    assert orch.run().ok
    monkeypatch.chdir(repo)
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "cache 60%" in out
    assert "total: $0.02, input 2,000 tokens (cache read 60%, cache write 600), output 100" in out


def test_a_fresh_fix_session_gets_the_whole_task_again(repo):
    config = config_from_dict({"agent": {"resume_sessions": False}})
    plan = Plan.from_dict({"goal": "the goal", "tasks": [
        {"id": "a", "title": "A", "prompt": "do a", "acceptance": ["a works"]}]})
    from ccorch.agent import fix_prompt, task_prompt
    from ccorch.verify import VerifyResult, verify_fix_prompt
    task = plan.tasks[0]
    whole = task_prompt(task, plan.goal)
    assert "Overall project goal: the goal" in whole and "- a works" in whole
    assert whole in fix_prompt(task, ["x"], include_task=True, goal=plan.goal)
    result = VerifyResult(False, 1, "boom", 0.1, False, False)
    assert whole in verify_fix_prompt(task, "check", result, include_task=True, goal=plan.goal)
    assert "Task ID: a" not in verify_fix_prompt(task, "check", result)


def test_verify_fix_without_resume(repo):
    import sys
    check = [sys.executable, "-c", "import pathlib, sys; sys.exit(1 if pathlib.Path('bad.txt').exists() else 0)"]
    config = config_from_dict({"agent": {"resume_sessions": False}, "review": {"enabled": False},
                               "verify": {"command": check, "timeout_seconds": 60}})
    plan = Plan.from_dict({"goal": "g", "tasks": [{"id": "a", "title": "A", "prompt": "do a"}]})
    steps = iter([write("bad.txt"), lambda cwd: (cwd / "bad.txt").unlink() or "fixed"])
    fake = FakeClaude(SubprocessRunner(), lambda t, p, cwd, a: next(steps)(Path(cwd)), usage=USAGE)
    from ccorch.verify import Verifier
    orch = Orchestrator(
        config=config, plan=plan, state=StateStore(state_path(repo, config)),
        agent=ClaudeAgent(config.agent, fake), worktrees=WorktreeManager(repo, config.git, fake),
        verifier=Verifier(config.verify, fake, None), log=lambda m: None,
    )
    assert orch.run().ok
    fix = fake.claude_calls[1]
    assert "--resume" not in fix["args"]
    assert fix["prompt"].startswith("The verification command") and "Task ID: a" in fix["prompt"]
    assert orch.state.get("a").input_tokens == 200


def test_failed_and_tampering_reviews_still_count_tokens(repo):
    def tamper(cwd):
        (cwd / "a.txt").write_text("changed by the reviewer")
        return verdict(True)
    orch, _ = build(repo, [write("a.txt"), tamper])
    assert not orch.run().ok
    assert orch.state.get("a").cache_read_tokens == 1200  # worker + the review that modified files

    from ccorch.state import TaskStatus
    orch, fake = build(repo, [write("b.txt"), lambda cwd: (False, "review crashed")])
    orch.state.update("a", status=TaskStatus.PENDING, commit=None, cache_read_tokens=0)
    orch.run()
    assert orch.state.get("a").cache_read_tokens == 1200


def test_retry_without_resume_starts_a_new_session(repo):
    from ccorch.state import TaskStatus
    orch, fake = build(repo, [lambda cwd: (False, "crashed"), write("a.txt"), review(True)],
                       resume_sessions=False)
    assert not orch.run().ok
    orch.state.update("a", status=TaskStatus.PENDING)
    assert orch.run().ok
    retry = fake.claude_calls[1]
    assert "--resume" not in retry["args"] and retry["prompt"].startswith("This is a retry")
    assert orch.state.get("a").input_tokens == 300


def test_bad_token_values_in_a_hand_edited_state_become_zero():
    from ccorch.state import TaskState
    state = TaskState.from_dict({"id": "a", "input_tokens": None, "output_tokens": "5",
                                 "cache_read_tokens": -1, "cache_write_tokens": 7})
    assert (state.input_tokens, state.output_tokens, state.cache_read_tokens, state.cache_write_tokens) == (0, 0, 0, 7)
