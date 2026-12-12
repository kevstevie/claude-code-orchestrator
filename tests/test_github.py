import pytest

from ccorch.agent import ClaudeAgent
from ccorch.config import GitHubConfig, config_from_dict
from ccorch.github import GitHubClient, GitHubError, issue_body, pr_body
from ccorch.orchestrator import Orchestrator, state_path
from ccorch.proc import SubprocessRunner
from ccorch.state import StateStore, TaskStatus
from ccorch.tasks import Plan, Task
from ccorch.worktree import WorktreeManager

from conftest import git
from fakes import FakeClaude, FakeGh, FakeRunner


def test_client_builds_gh_commands():
    runner = FakeRunner(lambda args, cwd, input: (0, "Creating issue\nhttps://github.com/o/r/issues/12\n"))
    client = GitHubClient(GitHubConfig(enabled=True, repo="o/r", labels=["bot", "x"]), runner)
    ref = client.create_issue("Title", "Body")
    assert (ref.number, ref.url) == (12, "https://github.com/o/r/issues/12")
    call = runner.calls[0]
    assert call["args"][:3] == ("gh", "issue", "create")
    assert call["input"] == "Body"
    assert call["args"][-2:] == ("--repo", "o/r")
    assert call["args"].count("--label") == 2


def test_pr_create_draft_flag_and_comment():
    runner = FakeRunner(lambda args, cwd, input: (0, "https://github.com/o/r/pull/3"))
    client = GitHubClient(GitHubConfig(enabled=True, draft=False, labels=[]), runner)
    ref = client.create_pr("ccorch/a", "main", "T", "B")
    assert ref.number == 3
    assert "--draft" not in runner.calls[0]["args"]
    assert "--repo" not in runner.calls[0]["args"]
    client.comment_pr(3, "looks good")
    assert runner.calls[1]["args"][:4] == ("gh", "pr", "comment", "3")
    assert runner.calls[1]["input"] == "looks good"


def test_errors_are_wrapped():
    runner = FakeRunner(lambda args, cwd, input: (1, "", "HTTP 403"))
    with pytest.raises(GitHubError, match="403"):
        GitHubClient(GitHubConfig(), runner).create_issue("t", "b")
    runner = FakeRunner(lambda args, cwd, input: (0, "no url here"))
    with pytest.raises(GitHubError, match="could not find"):
        GitHubClient(GitHubConfig(), runner).create_issue("t", "b")


def test_ensure_labels_creates_only_missing_ones():
    calls = []

    def handler(args, cwd, input):
        calls.append(args)
        if args[1:3] == ("label", "list"):
            return 0, '[{"name": "bot"}]'
        return 0, ""

    GitHubClient(GitHubConfig(labels=("bot", "new")), FakeRunner(handler)).ensure_labels()
    created = [a[3] for a in calls if a[1:3] == ("label", "create")]
    assert created == ["new"]


def test_bodies():
    task = Task(id="t", title="T", prompt="Do it", depends_on=("a",), acceptance=("works",))
    body = issue_body(task, goal="G")
    assert "<!-- ccorch:task=t -->" in body
    assert "**Goal:** G" in body and "- [ ] works" in body and "`a`" in body
    pr = pr_body(task, "changed x", 5, dependency_prs=[2])
    assert "Closes #5" in pr and "#2" in pr and "changed x" in pr and "also contains" in pr
    stacked = pr_body(task, "changed x", 5, dependency_prs=[2], stacked_on="ccorch/a")
    assert "targets `ccorch/a`" in stacked and "also contains" not in stacked


@pytest.fixture
def remote(repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    return bare


def test_orchestrator_opens_issue_and_pr_per_task(repo, remote):
    config = config_from_dict({"github": {"enabled": True}, "review": {"enabled": False}})
    plan = Plan.from_dict(
        {
            "goal": "demo",
            "tasks": [
                {"id": "a", "title": "Task A", "prompt": "do a", "acceptance": ["a works"]},
                {"id": "b", "title": "Task B", "prompt": "do b", "depends_on": ["a"]},
            ],
        }
    )
    gh = FakeGh(FakeClaude(SubprocessRunner()))
    orch = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=ClaudeAgent(config.agent, gh),
        worktrees=WorktreeManager(repo, config.git, gh),
        github=GitHubClient(config.github, gh, cwd=repo),
        log=lambda m: None,
    )
    summary = orch.run()
    assert summary.ok
    a, b = orch.state.get("a"), orch.state.get("b")
    assert gh.labels == ["ccorch"]
    assert gh.issues[a.issue_number]["title"] == "Task A"
    pr_a = gh.prs[a.pr_number]
    assert pr_a["head"] == "ccorch/a" and pr_a["base"] == "main" and pr_a["draft"]
    assert f"Closes #{a.issue_number}" in pr_a["body"]
    # b has one dependency with an open PR, so it is stacked on a's branch
    pr_b = gh.prs[b.pr_number]
    assert pr_b["base"] == "ccorch/a"
    assert f"#{a.pr_number}" in pr_b["body"] and "targets `ccorch/a`" in pr_b["body"]
    assert b.pr_url.endswith(f"/pull/{b.pr_number}")
    # both branches really reached the remote
    branches = git(remote, "branch", "--format=%(refname:short)").split()
    assert {"ccorch/a", "ccorch/b"} <= set(branches)

    # a rerun does not open duplicate issues or PRs, and existing labels are not recreated
    orch.state.update("b", status=TaskStatus.FAILED)
    orch.run()
    assert len(gh.issues) == 2 and len(gh.prs) == 2
    assert gh.labels == ["ccorch"]


def build_publishing(repo, gh_runner):
    config = config_from_dict({"github": {"enabled": True}, "review": {"enabled": False}})
    plan = Plan.from_dict({"goal": "demo", "tasks": [{"id": "a", "title": "Task A", "prompt": "do a"}]})
    return Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=ClaudeAgent(config.agent, gh_runner),
        worktrees=WorktreeManager(repo, config.git, gh_runner),
        github=GitHubClient(config.github, gh_runner, cwd=repo),
        log=lambda m: None,
    )


def test_lost_state_reuses_existing_issue_and_pr(repo, remote):
    gh = FakeGh(FakeClaude(SubprocessRunner()))
    assert build_publishing(repo, gh).run().ok
    (repo / ".ccorch" / "state.json").unlink()
    orch = build_publishing(repo, gh)
    assert orch.run().ok
    assert len(gh.issues) == 1 and len(gh.prs) == 1
    assert orch.state.get("a").pr_number == 2 and orch.state.get("a").issue_number == 1


def test_publish_failure_retries_without_rerunning_the_agent(repo, remote):
    fake = FakeClaude(SubprocessRunner())
    gh = FakeGh(fake)
    gh.fail_next[("pr", "create")] = "HTTP 502"
    orch = build_publishing(repo, gh)
    summary = orch.run()
    assert summary.failed == ["a"] and "502" in orch.state.get("a").error
    assert orch.run().ok
    assert len(fake.claude_calls) == 1  # the agent ran once
    assert len(gh.prs) == 1


def test_reset_forces_a_fresh_agent_run(repo, remote, monkeypatch):
    from ccorch.cli import main

    fake = FakeClaude(SubprocessRunner())
    gh = FakeGh(fake)
    assert build_publishing(repo, gh).run().ok
    monkeypatch.chdir(repo)
    assert main(["reset", "a"]) == 0
    assert build_publishing(repo, gh).run().ok
    assert len(fake.claude_calls) == 2 and len(gh.prs) == 1


def build_plan_orchestrator(repo, gh, tasks):
    config = config_from_dict({"github": {"enabled": True}, "review": {"enabled": False}})
    return Orchestrator(
        config=config,
        plan=Plan.from_dict({"goal": "demo", "tasks": tasks}),
        state=StateStore(state_path(repo, config)),
        agent=ClaudeAgent(config.agent, gh),
        worktrees=WorktreeManager(repo, config.git, gh),
        github=GitHubClient(config.github, gh, cwd=repo),
        log=lambda m: None,
    )


def test_pr_targets_the_base_branch_once_the_dependency_pr_is_closed(repo, remote):
    gh = FakeGh(FakeClaude(SubprocessRunner()))
    tasks = [
        {"id": "a", "title": "A", "prompt": "do a"},
        {"id": "b", "title": "B", "prompt": "do b", "depends_on": ["a"]},
    ]
    orch = build_plan_orchestrator(repo, gh, tasks)
    assert orch.run(only=["a"]).ok
    gh.prs[orch.state.get("a").pr_number]["open"] = False  # merged by a human
    assert orch.run(only=["b"]).ok
    assert gh.prs[orch.state.get("b").pr_number]["base"] == "main"


def test_pr_with_several_dependencies_targets_the_base_branch(repo, remote):
    gh = FakeGh(FakeClaude(SubprocessRunner()))
    tasks = [
        {"id": "a", "title": "A", "prompt": "do a"},
        {"id": "b", "title": "B", "prompt": "do b"},
        {"id": "c", "title": "C", "prompt": "do c", "depends_on": ["a", "b"]},
    ]
    orch = build_plan_orchestrator(repo, gh, tasks)
    assert orch.run().ok
    pr_c = gh.prs[orch.state.get("c").pr_number]
    assert pr_c["base"] == "main" and "also contains" in pr_c["body"]


def test_chains_stack_and_reruns_reuse_stacked_prs(repo, remote):
    gh = FakeGh(FakeClaude(SubprocessRunner()))
    tasks = [
        {"id": "a", "title": "A", "prompt": "do a"},
        {"id": "b", "title": "B", "prompt": "do b", "depends_on": ["a"]},
        {"id": "c", "title": "C", "prompt": "do c", "depends_on": ["b"]},
    ]
    orch = build_plan_orchestrator(repo, gh, tasks)
    assert orch.run().ok
    b, c = orch.state.get("b"), orch.state.get("c")
    assert gh.prs[b.pr_number]["base"] == "ccorch/a"
    assert gh.prs[c.pr_number]["base"] == "ccorch/b"
    assert f"#{b.pr_number}" in gh.prs[c.pr_number]["body"]

    # state lost: the rerun finds the stacked PR instead of opening a duplicate
    (repo / ".ccorch" / "state.json").unlink()
    orch = build_plan_orchestrator(repo, gh, tasks)
    assert orch.run().ok
    assert len(gh.prs) == 3 and orch.state.get("c").pr_number == c.pr_number


def test_rerun_restores_a_deleted_local_branch_from_the_remote(repo, remote):
    fake = FakeClaude(SubprocessRunner())
    gh = FakeGh(fake)
    orch = build_publishing(repo, gh)
    assert orch.run().ok
    pushed = orch.state.get("a").commit
    orch.worktrees.remove("a")
    git(repo, "branch", "-D", "ccorch/a")
    git(repo, "update-ref", "-d", "refs/ccorch/start/a")
    orch.state.update("a", status=TaskStatus.FAILED)
    assert orch.run().ok
    assert len(fake.claude_calls) == 1  # the pushed work was reused, not redone
    assert git(repo, "rev-parse", "ccorch/a").strip() == pushed
    assert len(gh.prs) == 1
