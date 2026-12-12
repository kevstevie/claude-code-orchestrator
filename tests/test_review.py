import json
from pathlib import Path

import pytest

from ccorch.agent import ClaudeAgent
from ccorch.config import ReviewConfig, config_from_dict
from ccorch.github import GitHubClient
from ccorch.orchestrator import Orchestrator, state_path
from ccorch.proc import SubprocessRunner
from ccorch.review import Reviewer, format_review_comment, parse_verdict, review_prompt, ReviewVerdict
from ccorch.state import StateStore, TaskStatus
from ccorch.tasks import Plan, Task
from ccorch.worktree import WorktreeManager

from conftest import git
from fakes import FakeClaude, FakeGh, FakeRunner, claude_json


def verdict_text(approved, comments=(), summary="s"):
    return "Reasoning...\n```json\n" + json.dumps(
        {"approved": approved, "summary": summary, "comments": list(comments)}
    ) + "\n```"


def test_parse_verdict_variants():
    v = parse_verdict(verdict_text(False, ["add a test"], "missing test"))
    assert not v.approved and v.comments == ("add a test",) and v.summary == "missing test"
    assert parse_verdict('ok {"approved": true, "summary": "fine"}').approved
    # the last JSON verdict wins
    two = verdict_text(False, ["x"]) + "\nOn reflection:\n" + verdict_text(True)
    assert parse_verdict(two).approved
    # "approved": "yes" is not a real approval
    assert not parse_verdict('{"approved": "yes"}').approved
    bad = parse_verdict("no json here")
    assert not bad.approved and "could not be parsed" in bad.comments[0]


def test_review_prompt_truncates_large_diffs():
    task = Task(id="t", title="T", prompt="p", acceptance=("ok",))
    small = review_prompt(task, "+line", goal="G")
    assert "+line" in small and "- ok" in small and "truncated" not in small
    big = review_prompt(task, "x" * 70_000)
    assert "truncated" in big and len(big) < 65_000


def test_reviewer_uses_read_only_tools(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(result=verdict_text(True), cost=0.2)))
    reviewer = Reviewer(ReviewConfig(), ClaudeAgent(config_from_dict({}).agent, runner))
    verdict = reviewer.review(Task(id="t", title="T", prompt="p"), "+x", tmp_path)
    assert verdict.approved and verdict.cost_usd == 0.2
    args = runner.calls[0]["args"]
    assert args[args.index("--allowedTools") + 1] == "Read,Glob,Grep"
    assert args[args.index("--permission-mode") + 1] == "plan"


def test_reviewer_run_failure_is_not_an_approval(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (1, claude_json(result="rate limited", is_error=True)))
    reviewer = Reviewer(ReviewConfig(), ClaudeAgent(config_from_dict({}).agent, runner))
    verdict = reviewer.review(Task(id="t", title="T", prompt="p"), "+x", tmp_path)
    assert not verdict.approved and "rate limited" in verdict.summary


def test_format_review_comment():
    text = format_review_comment(ReviewVerdict(False, "needs work", ("fix x",)), 1, 2)
    assert "Changes requested" in text and "- fix x" in text and "will address" in text
    assert "human decision" in format_review_comment(ReviewVerdict(False, "no", ()), 3, 2)
    assert "Approved" in format_review_comment(ReviewVerdict(True, "good"), 1, 2)


def scripted_claude(review_results):
    """Worker writes files; reviewer answers from the given list of verdicts in order."""
    reviews = iter(review_results)

    def behaviour(task_id, prompt, cwd, args):
        if prompt.startswith("You are reviewing"):
            return verdict_text(*next(reviews))
        name = "fix.txt" if prompt.startswith("A reviewer looked") else f"{task_id}.txt"
        Path(cwd, name).write_text(prompt[:20])
        return "worked"

    return behaviour


def build(repo, behaviour, max_fix_rounds=2, github=False):
    config = config_from_dict({"review": {"max_fix_rounds": max_fix_rounds}, "github": {"enabled": github}})
    plan = Plan.from_dict({"goal": "g", "tasks": [{"id": "a", "title": "A", "prompt": "do a"}]})
    fake = FakeClaude(SubprocessRunner(), behaviour)
    runner = FakeGh(fake)
    agent = ClaudeAgent(config.agent, runner)
    orch = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=agent,
        worktrees=WorktreeManager(repo, config.git, runner),
        github=GitHubClient(config.github, runner, cwd=repo) if github else None,
        reviewer=Reviewer(config.review, agent),
        log=lambda m: None,
    )
    return orch, fake, runner



def test_changes_requested_then_fixed_then_approved(repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")

    orch, fake, gh = build(repo, scripted_claude([(False, ["add tests"]), (True,)]), github=True)
    summary = orch.run()
    assert summary.ok
    state = orch.state.get("a")
    assert state.review_rounds == 2 and state.review_approved is True
    prompts = [c["prompt"] for c in fake.claude_calls]
    assert prompts[0].startswith("Overall project goal")
    assert prompts[1].startswith("You are reviewing")
    assert prompts[2].startswith("A reviewer looked") and "add tests" in prompts[2]
    fix_args = fake.claude_calls[2]["args"]
    assert fix_args[fix_args.index("--resume") + 1] == "sess-1"
    assert prompts[3].startswith("You are reviewing") and "fix.txt" in prompts[3]
    # one PR comment per review round, and the fix commit was pushed
    assert [n for n, _ in gh.comments] == [state.pr_number, state.pr_number]
    assert "Changes requested" in gh.comments[0][1] and "Approved" in gh.comments[1][1]
    log = git(bare, "log", "--format=%s", "ccorch/a")
    assert "Address review for a (round 1)" in log


def test_never_approved_needs_human(repo):
    orch, fake, _ = build(repo, scripted_claude([(False, ["x"]), (False, ["y"])]), max_fix_rounds=1)
    summary = orch.run()
    assert summary.needs_human == ["a"]
    state = orch.state.get("a")
    assert state.status is TaskStatus.NEEDS_HUMAN and state.review_rounds == 2
    assert "review not approved" in state.error
    # cost of worker, two reviews and one fix is recorded
    assert state.cost_usd == pytest.approx(0.04)


def test_zero_fix_rounds_means_review_only(repo):
    orch, fake, _ = build(repo, scripted_claude([(False, ["x"])]), max_fix_rounds=0)
    assert orch.run().needs_human == ["a"]
    assert len(fake.claude_calls) == 2
