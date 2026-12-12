import threading
from pathlib import Path

import pytest

from ccorch.agent import ClaudeAgent
from ccorch.config import Config, config_from_dict
from ccorch.orchestrator import Orchestrator, state_path
from ccorch.proc import SubprocessRunner
from ccorch.state import StateStore, TaskStatus
from ccorch.tasks import Plan
from ccorch.worktree import WorktreeManager

from conftest import git
from fakes import FakeClaude


def make_plan(*specs):
    return Plan.from_dict(
        {
            "goal": "demo",
            "tasks": [{"id": i, "title": f"Title {i}", "prompt": f"do {i}", "depends_on": list(d)} for i, d in specs],
        }
    )


def build(repo, plan, behaviour=None, config: Config | None = None):
    config = config or config_from_dict({"max_parallel": 2})
    runner = FakeClaude(SubprocessRunner(), behaviour)
    orch = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=ClaudeAgent(config.agent, runner),
        worktrees=WorktreeManager(repo, config.git, runner),
        log=lambda msg: None,
    )
    return orch, runner


def test_runs_all_tasks_in_dependency_order(repo):
    plan = make_plan(("a", []), ("b", ["a"]), ("c", ["b"]))
    orch, runner = build(repo, plan)
    summary = orch.run()
    assert summary.ok and summary.succeeded == ["a", "b", "c"]
    assert [c["task_id"] for c in runner.claude_calls] == ["a", "b", "c"]
    # c's branch carries the work of its dependencies
    c_path = orch.worktrees.path_for("c")
    assert {"a.txt", "b.txt", "c.txt"} <= {p.name for p in c_path.iterdir()}
    log = git(c_path, "log", "--format=%s", "main..HEAD")
    assert "Title c" in log
    state = orch.state.get("c")
    assert state.branch == "ccorch/c" and state.commit and state.session_id == "sess-1"
    assert state.cost_usd == pytest.approx(0.01)


def test_independent_tasks_run_in_parallel(repo):
    # two agents must be inside the agent call at the same time for the barrier to open
    barrier = threading.Barrier(2, timeout=10)
    active, peak, lock = [0], [0], threading.Lock()

    def together(task_id, prompt, cwd, args):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        if task_id in ("a", "b"):
            barrier.wait()
        Path(cwd, f"{task_id}.txt").write_text("x")
        with lock:
            active[0] -= 1
        return "ok"

    plan = make_plan(("a", []), ("b", []), ("c", []))
    orch, _ = build(repo, plan, together, config_from_dict({"max_parallel": 2}))
    assert orch.run().ok
    assert peak[0] == 2  # never more than max_parallel


def test_failure_skips_dependents_but_not_independent_tasks(repo):
    def behaviour(task_id, prompt, cwd, args):
        if task_id == "a":
            return False, "boom"
        Path(cwd, f"{task_id}.txt").write_text("x")
        return "ok"

    plan = make_plan(("a", []), ("b", ["a"]), ("c", ["b"]), ("d", []))
    orch, _ = build(repo, plan, behaviour)
    summary = orch.run()
    assert summary.failed == ["a"]
    assert sorted(summary.skipped) == ["b", "c"]
    assert summary.succeeded == ["d"]
    assert "boom" in orch.state.get("a").error
    assert "dependency a" in orch.state.get("b").error


def test_no_changes_is_a_failure(repo):
    orch, _ = build(repo, make_plan(("a", [])), lambda *a: "I did nothing")
    summary = orch.run()
    assert summary.failed == ["a"]
    assert "without changing" in orch.state.get("a").error


def test_resume_retries_only_unfinished_tasks(repo):
    calls = []

    def flaky(task_id, prompt, cwd, args):
        calls.append(task_id)
        if task_id == "b" and calls.count("b") == 1:
            return False, "transient"
        Path(cwd, f"{task_id}.txt").write_text("x")
        return "ok"

    plan = make_plan(("a", []), ("b", ["a"]))
    orch, _ = build(repo, plan, flaky)
    assert orch.run().failed == ["b"]
    # a fresh orchestrator reads the saved state and only reruns b
    orch2, _ = build(repo, plan, flaky)
    summary = orch2.run()
    assert summary.ok
    assert calls == ["a", "b", "b"]
    assert orch2.state.get("b").attempts == 2


def test_only_runs_selected_tasks(repo):
    plan = make_plan(("a", []), ("b", ["a"]), ("c", []))
    orch, runner = build(repo, plan)
    summary = orch.run(only=["c"])
    assert summary.succeeded == ["c"]
    assert [c["task_id"] for c in runner.claude_calls] == ["c"]
    # b depends on a, which is not selected and has not run
    summary = orch.run(only=["b"])
    assert summary.skipped == ["b"]
    with pytest.raises(KeyError):
        orch.run(only=["zzz"])


def test_stale_running_state_is_retried(repo):
    plan = make_plan(("a", []))
    orch, _ = build(repo, plan)
    orch.state.sync(["a"])
    orch.state.update("a", status=TaskStatus.RUNNING)
    assert orch.run().succeeded == ["a"]


def test_dependent_task_that_changes_nothing_fails(repo):
    def behaviour(task_id, prompt, cwd, args):
        if task_id == "a":
            Path(cwd, "a.txt").write_text("x")
        return "ok"

    orch, _ = build(repo, make_plan(("a", []), ("b", ["a"])), behaviour)
    summary = orch.run()
    assert summary.succeeded == ["a"] and summary.failed == ["b"]
    assert "without changing" in orch.state.get("b").error


def test_retry_discards_uncommitted_leftovers_and_resumes(repo):
    attempts = []

    def behaviour(task_id, prompt, cwd, args):
        attempts.append((prompt, args))
        if len(attempts) == 1:
            Path(cwd, "junk.txt").write_text("half-done")
            return False, "crashed"
        Path(cwd, "real.txt").write_text("done")
        return "ok"

    plan = make_plan(("a", []))
    orch, _ = build(repo, plan, behaviour)
    assert orch.run().failed == ["a"]
    assert orch.run().ok
    path = orch.worktrees.path_for("a")
    files = git(path, "ls-files").split()
    assert "real.txt" in files and "junk.txt" not in files
    retry_prompt, retry_args = attempts[1]
    assert retry_prompt.startswith("This is a retry") and "crashed" in retry_prompt
    assert retry_args[retry_args.index("--resume") + 1] == "sess-1"


def test_needs_human_waits_until_named_or_reset(repo):
    plan = make_plan(("a", []), ("b", ["a"]))
    orch, runner = build(repo, plan)
    orch.state.sync(plan.ids)
    orch.state.update("a", status=TaskStatus.NEEDS_HUMAN)
    summary = orch.run()
    assert summary.needs_human == ["a"] and summary.skipped == ["b"]
    assert runner.claude_calls == []
    summary = orch.run(only=["a", "b"])
    assert summary.ok


def test_two_runs_cannot_overlap(repo):
    from ccorch.state import RunLocked, run_lock

    plan = make_plan(("a", []))
    orch, _ = build(repo, plan)
    with run_lock(orch.state.path.parent):
        with pytest.raises(RunLocked):
            orch.run()
    assert orch.run().ok


def test_agent_commits_by_itself(repo):
    def behaviour(task_id, prompt, cwd, args):
        Path(cwd, "self.txt").write_text("x")
        git(cwd, "add", "-A")
        git(cwd, "commit", "-q", "-m", "agent commit")
        return "ok"

    orch, _ = build(repo, make_plan(("a", [])), behaviour)
    assert orch.run().ok
    path = orch.worktrees.path_for("a")
    assert orch.state.get("a").commit == git(path, "rev-parse", "HEAD").strip()
