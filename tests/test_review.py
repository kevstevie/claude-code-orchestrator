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
    assert not bad.approved and bad.error and bad.comments == ()


def test_parse_verdict_never_falls_back_to_an_earlier_approval():
    # a broken final fenced block must not let an earlier quoted approval win
    text = verdict_text(True) + "\nActually:\n```json\n{\"approved\": false, \"summary\": \n```"
    v = parse_verdict(text)
    assert not v.approved and v.error
    # without fences, braces inside strings do not confuse the parser
    text = 'Example: {"approved": true}. Verdict: {"approved": false, "summary": "a } b", "comments": ["c"]}'
    v = parse_verdict(text)
    assert not v.approved and not v.error and v.summary == "a } b"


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
    assert args[args.index("--disallowedTools") + 1] == "Edit,Write,NotebookEdit,Bash"


def test_reviewer_drops_write_tools_and_extra_args(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(result=verdict_text(True))))
    agent_config = config_from_dict({"agent": {"extra_args": ["--dangerously-skip-permissions"]}}).agent
    reviewer = Reviewer(ReviewConfig(allowed_tools=("Read", "Edit")), ClaudeAgent(agent_config, runner))
    reviewer.review(Task(id="t", title="T", prompt="p"), "+x", tmp_path)
    args = runner.calls[0]["args"]
    assert args[args.index("--allowedTools") + 1] == "Read"
    assert "--dangerously-skip-permissions" not in args


def test_reviewer_run_failure_is_not_an_approval(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (1, claude_json(result="rate limited", is_error=True)))
    reviewer = Reviewer(ReviewConfig(), ClaudeAgent(config_from_dict({}).agent, runner))
    verdict = reviewer.review(Task(id="t", title="T", prompt="p"), "+x", tmp_path)
    assert not verdict.approved and verdict.error and "rate limited" in verdict.summary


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


def build(repo, behaviour, max_fix_rounds=2, github=False, ready=False, tasks=None, log=None, review=True,
          recorder=None):
    config = config_from_dict({
        "review": {"max_fix_rounds": max_fix_rounds},
        "github": {"enabled": github, "ready_when_approved": ready},
    })
    plan = Plan.from_dict({"goal": "g", "tasks": tasks or [{"id": "a", "title": "A", "prompt": "do a"}]})
    fake = FakeClaude(SubprocessRunner(), behaviour)
    runner = FakeGh(fake)
    agent = ClaudeAgent(config.agent, runner, recorder=recorder)
    orch = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=agent,
        worktrees=WorktreeManager(repo, config.git, runner),
        github=GitHubClient(config.github, runner, cwd=repo) if github else None,
        reviewer=Reviewer(config.review, agent) if review else None,
        log=log.append if log is not None else (lambda m: None),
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


def test_review_loop_logs_every_run_in_order(repo, tmp_path):
    from ccorch.runlog import RunRecorder

    recorder = RunRecorder(tmp_path / "logs")
    orch, _, _ = build(repo, scripted_claude([(False, ["x"]), (True,)]), recorder=recorder)
    assert orch.run().ok
    names = sorted(p.name for p in (tmp_path / "logs" / "a").glob("*.json"))
    assert names == ["001-worker.json", "002-review.json", "003-fix.json", "004-review.json"]


def test_zero_fix_rounds_means_review_only(repo):
    orch, fake, _ = build(repo, scripted_claude([(False, ["x"])]), max_fix_rounds=0)
    assert orch.run().needs_human == ["a"]
    assert len(fake.claude_calls) == 2


def test_unparseable_review_goes_to_a_human_without_a_fix_round(repo):
    def behaviour(task_id, prompt, cwd, args):
        if prompt.startswith("You are reviewing"):
            return "I could not decide."
        Path(cwd, f"{task_id}.txt").write_text("x")
        return "worked"

    orch, fake, _ = build(repo, behaviour)
    assert orch.run().needs_human == ["a"]
    assert len(fake.claude_calls) == 2  # worker + one review, no fix run
    assert "review failed" in orch.state.get("a").error


def test_reviewer_that_edits_files_is_not_trusted(repo):
    def behaviour(task_id, prompt, cwd, args):
        if prompt.startswith("You are reviewing"):
            Path(cwd, "sneaky.txt").write_text("x")
            return verdict_text(True)
        Path(cwd, f"{task_id}.txt").write_text("x")
        return "worked"

    orch, fake, _ = build(repo, behaviour)
    assert orch.run().needs_human == ["a"]
    worktree = Path(orch.state.get("a").worktree)
    assert not (worktree / "sneaky.txt").exists()
    assert "modified files" in orch.state.get("a").error


def test_fix_run_that_changes_nothing_goes_to_a_human(repo):
    def behaviour(task_id, prompt, cwd, args):
        if prompt.startswith("You are reviewing"):
            return verdict_text(False, ["x"])
        if not prompt.startswith("A reviewer looked"):
            Path(cwd, f"{task_id}.txt").write_text("x")
        return "worked"

    orch, fake, _ = build(repo, behaviour)
    assert orch.run().needs_human == ["a"]
    assert len(fake.claude_calls) == 3
    assert "changed nothing" in orch.state.get("a").error


def test_failed_pr_comment_does_not_fail_the_task(repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    orch, fake, gh = build(repo, scripted_claude([(True,)]), github=True)
    gh.fail_next[("pr", "comment")] = "HTTP 502"
    assert orch.run().ok
    assert orch.state.get("a").review_approved is True


def with_remote(repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")


@pytest.mark.parametrize("ready", [True, False])
def test_approved_draft_pr_is_marked_ready_only_when_configured(repo, tmp_path, ready):
    with_remote(repo, tmp_path)
    orch, fake, gh = build(repo, scripted_claude([(True,)]), github=True, ready=ready)
    assert orch.run().ok
    assert gh.prs[orch.state.get("a").pr_number]["draft"] is (not ready)


def test_unapproved_pr_stays_draft(repo, tmp_path):
    with_remote(repo, tmp_path)
    orch, fake, gh = build(repo, scripted_claude([(False, ["x"])]), max_fix_rounds=0, github=True, ready=True)
    assert orch.run().needs_human == ["a"]
    assert gh.prs[orch.state.get("a").pr_number]["draft"] is True


def test_failure_to_mark_ready_does_not_fail_the_task(repo, tmp_path):
    with_remote(repo, tmp_path)
    log = []
    orch, fake, gh = build(repo, scripted_claude([(True,)]), github=True, ready=True, log=log)
    gh.fail_next[("pr", "ready")] = "HTTP 502"
    assert orch.run().ok
    assert gh.prs[orch.state.get("a").pr_number]["draft"] is True
    assert any("could not mark" in line and "502" in line for line in log)


def test_ready_after_a_fix_round(repo, tmp_path):
    with_remote(repo, tmp_path)
    orch, fake, gh = build(repo, scripted_claude([(False, ["x"]), (True,)]), github=True, ready=True)
    assert orch.run().ok
    assert gh.prs[orch.state.get("a").pr_number]["draft"] is False


def test_pr_stays_draft_while_its_dependency_pr_is_open(repo, tmp_path):
    with_remote(repo, tmp_path)
    tasks = [
        {"id": "a", "title": "A", "prompt": "do a"},
        {"id": "b", "title": "B", "prompt": "do b", "depends_on": ["a"]},
    ]
    orch, fake, gh = build(repo, scripted_claude([(True,), (True,)]), github=True, ready=True, tasks=tasks)
    assert orch.run().ok
    assert gh.prs[orch.state.get("a").pr_number]["draft"] is False
    assert gh.prs[orch.state.get("b").pr_number]["draft"] is True


def test_ready_when_approved_without_review_warns(repo, tmp_path):
    with_remote(repo, tmp_path)
    log = []
    orch, fake, gh = build(repo, scripted_claude([]), github=True, ready=True, log=log, review=False)
    assert orch.run().ok
    assert any("ready_when_approved does nothing" in line for line in log)
    assert gh.prs[orch.state.get("a").pr_number]["draft"] is True
