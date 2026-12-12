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


def test_bodies():
    task = Task(id="t", title="T", prompt="Do it", depends_on=("a",), acceptance=("works",))
    body = issue_body(task, goal="G")
    assert "**Goal:** G" in body and "- [ ] works" in body and "`a`" in body
    pr = pr_body(task, "changed x", 5, dependency_prs=[2])
    assert "Closes #5" in pr and "#2" in pr and "changed x" in pr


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
    assert f"#{a.pr_number}" in gh.prs[b.pr_number]["body"]
    assert b.pr_url.endswith(f"/pull/{b.pr_number}")
    # both branches really reached the remote
    branches = git(remote, "branch", "--format=%(refname:short)").split()
    assert {"ccorch/a", "ccorch/b"} <= set(branches)

    # a rerun does not open duplicate issues or PRs
    orch.state.update("b", status=TaskStatus.FAILED)
    orch.run()
    assert len(gh.issues) == 2 and len(gh.prs) == 2
