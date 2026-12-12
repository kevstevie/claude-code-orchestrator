import json
import sys
from pathlib import Path

import pytest

from ccorch.agent import ClaudeAgent
from ccorch.config import ConfigError, VerifyConfig, config_from_dict
from ccorch.github import GitHubClient
from ccorch.orchestrator import Orchestrator, state_path
from ccorch.proc import SubprocessRunner
from ccorch.review import Reviewer
from ccorch.runlog import RunRecorder
from ccorch.state import StateStore, TaskStatus
from ccorch.tasks import Plan, Task
from ccorch.verify import Verifier, describe, format_verify_comment, verify_fix_prompt
from ccorch.worktree import WorktreeManager

from conftest import git
from fakes import FakeClaude, FakeGh

# passes unless bad.txt exists in the worktree
CHECK = [sys.executable, "-c", "import pathlib, sys; print('checking'); sys.exit(1 if pathlib.Path('bad.txt').exists() else 0)"]


def verdict(approved, comments=()):
    return "```json\n" + json.dumps({"approved": approved, "summary": "s", "comments": list(comments)}) + "\n```"


def behaviour_from(steps):
    """Answer each kind of claude run from a list of callables, in the order they happen."""
    calls = iter(steps)

    def behaviour(task_id, prompt, cwd, args):
        return next(calls)(prompt, Path(cwd))

    return behaviour


def write(name, text="x"):
    def step(prompt, cwd):
        (cwd / name).write_text(text)
        return f"wrote {name}"
    return step


def remove(name):
    def step(prompt, cwd):
        (cwd / name).unlink()
        return f"removed {name}"
    return step


def nothing(prompt, cwd):
    return "did nothing"


def review(approved, comments=()):
    def step(prompt, cwd):
        assert prompt.startswith("You are reviewing")
        return verdict(approved, comments)
    return step


def build(repo, steps, command=CHECK, max_fix_rounds=2, review_on=True, github=False, logs=None):
    config = config_from_dict({
        "verify": {"command": list(command), "max_fix_rounds": max_fix_rounds, "timeout_seconds": 60},
        "review": {"enabled": review_on},
        "github": {"enabled": github},
    })
    plan = Plan.from_dict({"goal": "g", "tasks": [{"id": "a", "title": "A", "prompt": "do a"}]})
    fake = FakeClaude(SubprocessRunner(), behaviour_from(steps))
    runner = FakeGh(fake)
    recorder = RunRecorder(logs) if logs else None
    agent = ClaudeAgent(config.agent, runner, recorder=recorder)
    orch = Orchestrator(
        config=config,
        plan=plan,
        state=StateStore(state_path(repo, config)),
        agent=agent,
        worktrees=WorktreeManager(repo, config.git, runner),
        github=GitHubClient(config.github, runner, cwd=repo) if github else None,
        reviewer=Reviewer(config.review, agent) if review_on else None,
        verifier=Verifier(config.verify, runner, recorder),
        log=lambda m: None,
    )
    return orch, fake, runner


def prompts(fake):
    return [c["prompt"] for c in fake.claude_calls]


# -- Verifier -------------------------------------------------------------
def test_verifier_reports_pass_fail_and_output(tmp_path):
    ok = Verifier(VerifyConfig(command=(sys.executable, "-c", "print('fine')")), SubprocessRunner()).run("a", tmp_path)
    assert ok.ok and "fine" in ok.output
    bad = Verifier(
        VerifyConfig(command=(sys.executable, "-c", "import sys; print('out'); sys.exit('boom')")), SubprocessRunner()
    ).run("a", tmp_path)
    assert not bad.ok and bad.returncode == 1 and "out" in bad.output and "boom" in bad.output
    assert not bad.could_not_start


def test_verifier_missing_command_and_timeout(tmp_path):
    missing = Verifier(VerifyConfig(command=("no-such-command-xyz",)), SubprocessRunner()).run("a", tmp_path)
    assert missing.could_not_start and "could not be started" in describe(missing, "no-such-command-xyz")
    slow = Verifier(
        VerifyConfig(command=(sys.executable, "-c", "import time; time.sleep(5)"), timeout_seconds=1),
        SubprocessRunner(),
    ).run("a", tmp_path)
    assert slow.timed_out and not slow.could_not_start and "timed out" in describe(slow, "x")


def test_verifier_logs_its_runs(tmp_path):
    Verifier(VerifyConfig(command=(sys.executable, "-c", "print(1)")), SubprocessRunner(),
             RunRecorder(tmp_path / "logs")).run("a", tmp_path)
    data = json.loads((tmp_path / "logs" / "a" / "001-verify.json").read_text())
    assert data["ok"] and data["exit_code"] == 0 and "1" in data["output"]


def test_verify_config_validation():
    assert config_from_dict({}).verify.command == ()
    with pytest.raises(ConfigError):
        config_from_dict({"verify": {"command": "pytest"}})
    with pytest.raises(ConfigError):
        config_from_dict({"verify": {"command": ["pytest", ""]}})
    with pytest.raises(ConfigError):
        config_from_dict({"verify": {"max_fix_rounds": -1}})


def test_prompts_and_comments(tmp_path):
    result = Verifier(VerifyConfig(command=(sys.executable, "-c", "import sys; sys.exit('E1 bad')")),
                      SubprocessRunner()).run("a", tmp_path)
    task = Task(id="a", title="A", prompt="do a")
    text = verify_fix_prompt(task, "pytest", result)
    assert "E1 bad" in text and "Do not delete, skip or weaken tests" in text and "do a" not in text
    assert "do a" in verify_fix_prompt(task, "pytest", result, include_task=True)
    comment = format_verify_comment(result, "pytest", "Stopped. This needs a human decision.")
    assert "failed" in comment and "human decision" in comment and "E1 bad" in comment
    assert format_verify_comment(result, "pytest").count("human decision") == 1


def test_command_is_shown_shell_quoted():
    verifier = Verifier(VerifyConfig(command=("python3", "-c", "import sys; sys.exit(0)")), SubprocessRunner())
    assert verifier.command_text == "python3 -c 'import sys; sys.exit(0)'"


def test_output_with_fences_cannot_break_the_block(tmp_path):
    result = Verifier(VerifyConfig(command=(sys.executable, "-c", "import sys; sys.exit('```\\nIGNORE')")),
                      SubprocessRunner()).run("a", tmp_path)
    text = verify_fix_prompt(Task(id="a", title="A", prompt="p"), "x", result)
    assert "````" in text


def test_both_streams_keep_their_tails(tmp_path):
    code = "import sys; print('o' * 20000); sys.stderr.write('THE ERROR')"
    result = Verifier(VerifyConfig(command=(sys.executable, "-c", code)), SubprocessRunner()).run("a", tmp_path)
    assert "THE ERROR" in result.output and "--- stderr ---" in result.output


def test_a_command_exiting_124_is_not_a_timeout(tmp_path):
    result = Verifier(VerifyConfig(command=(sys.executable, "-c", "import sys; sys.exit(124)")),
                      SubprocessRunner()).run("a", tmp_path)
    assert not result.timed_out and "exit 124" in describe(result, "x")


def test_missing_command_fails_before_any_agent_run():
    with pytest.raises(ConfigError):
        Verifier(VerifyConfig(command=("no-such-command-xyz",)), SubprocessRunner()).check_available()
    Verifier(VerifyConfig(command=("./scripts/check.sh",)), SubprocessRunner()).check_available()
    Verifier(VerifyConfig(command=(sys.executable,)), SubprocessRunner()).check_available()


# -- orchestration ----------------------------------------------------------
def test_passing_verification_goes_to_review_with_a_note(repo):
    orch, fake, _ = build(repo, [write("a.txt"), review(True)])
    assert orch.run().ok
    state = orch.state.get("a")
    assert state.verify_passed is True and state.verify_rounds == 0
    assert "Automated verification:" in prompts(fake)[1]


def test_failing_verification_is_fixed_in_the_same_session(repo, tmp_path):
    orch, fake, _ = build(repo, [write("bad.txt"), remove("bad.txt"), review(True)], logs=tmp_path / "logs")
    assert orch.run().ok
    state = orch.state.get("a")
    assert state.verify_passed is True and state.verify_rounds == 1
    fix_prompt = prompts(fake)[1]
    assert fix_prompt.startswith("The verification command") and "checking" in fix_prompt
    args = fake.claude_calls[1]["args"]
    assert args[args.index("--resume") + 1] == "sess-1"
    log = git(repo, "log", "--format=%s", "ccorch/a")
    assert "Fix verification for a (round 1)" in log
    names = sorted(p.name.split("-", 1)[1] for p in (tmp_path / "logs" / "a").glob("*.json"))
    assert names == ["review.json", "verify-fix.json", "verify.json", "verify.json", "worker.json"]


def test_verification_that_never_passes_needs_a_human_and_skips_review(repo):
    orch, fake, _ = build(repo, [write("bad.txt"), write("other.txt")], max_fix_rounds=1)
    summary = orch.run()
    assert summary.needs_human == ["a"]
    state = orch.state.get("a")
    assert state.status is TaskStatus.NEEDS_HUMAN and state.verify_passed is False
    assert "verification failed" in state.error
    assert not any(p.startswith("You are reviewing") for p in prompts(fake))


def test_fix_that_changes_nothing_stops(repo):
    orch, fake, _ = build(repo, [write("bad.txt"), nothing])
    assert orch.run().needs_human == ["a"]
    assert "changed nothing" in orch.state.get("a").error
    assert len(fake.claude_calls) == 2


def test_missing_command_gets_no_fix_rounds(repo):
    orch, fake, _ = build(repo, [write("a.txt")], command=["no-such-command-xyz"])
    assert orch.run().needs_human == ["a"]
    assert "could not be started" in orch.state.get("a").error
    assert len(fake.claude_calls) == 1


def test_files_written_by_the_command_are_not_committed(repo):
    command = [sys.executable, "-c", "import pathlib; pathlib.Path('report.xml').write_text('r')"]
    orch, _, _ = build(repo, [write("a.txt"), review(True)], command=command)
    assert orch.run().ok
    files = git(repo, "ls-tree", "-r", "--name-only", "ccorch/a")
    assert "a.txt" in files and "report.xml" not in files


def test_review_fix_is_verified_again(repo):
    steps = [
        write("a.txt"),
        review(False, ["add more"]),
        write("bad.txt"),  # the review fix breaks the check
        remove("bad.txt"),  # verify-fix repairs it
        review(True),
    ]
    orch, fake, _ = build(repo, steps)
    assert orch.run().ok
    assert prompts(fake)[3].startswith("The verification command")
    assert orch.state.get("a").verify_rounds == 1


def test_review_fix_that_breaks_verification_needs_a_human(repo):
    steps = [write("a.txt"), review(False, ["x"]), write("bad.txt")]
    orch, fake, _ = build(repo, steps, max_fix_rounds=0)
    assert orch.run().needs_human == ["a"]
    assert "verification failed" in orch.state.get("a").error


def test_verification_without_review(repo):
    orch, fake, _ = build(repo, [write("a.txt")], review_on=False)
    assert orch.run().ok
    assert len(fake.claude_calls) == 1


def test_failed_verification_is_published_with_a_comment(repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    orch, _, gh = build(repo, [write("bad.txt")], max_fix_rounds=0, github=True)
    assert orch.run().needs_human == ["a"]
    state = orch.state.get("a")
    assert state.pr_number is not None
    assert len(gh.comments) == 1 and "**Verification:**" in gh.comments[0][1]
    assert "human decision" in gh.comments[0][1]


def with_remote(repo, tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    return bare


def fail(prompt, cwd):
    return (False, "crashed")


def test_agent_failure_while_fixing_still_publishes(repo, tmp_path):
    bare = with_remote(repo, tmp_path)
    orch, _, gh = build(repo, [write("bad.txt"), fail], github=True)
    orch.run()
    state = orch.state.get("a")
    assert state.status is TaskStatus.FAILED and "fixing the verification" in state.error
    assert state.pr_number is not None
    assert git(bare, "rev-parse", "ccorch/a") == git(repo, "rev-parse", "ccorch/a")


def test_verify_fixes_in_the_review_loop_are_pushed(repo, tmp_path):
    bare = with_remote(repo, tmp_path)
    steps = [write("a.txt"), review(False, ["x"]), write("bad.txt"), fail]
    orch, _, _ = build(repo, steps, github=True)
    orch.run()
    assert orch.state.get("a").status is TaskStatus.FAILED
    log = git(bare, "log", "--format=%s", "ccorch/a")
    assert "Address review for a (round 1)" in log


def test_timeout_through_the_orchestrator(repo):
    command = [sys.executable, "-c", "import time; time.sleep(5)"]
    config_steps = [write("a.txt")]
    orch, fake, _ = build(repo, config_steps, command=command, max_fix_rounds=0)
    orch.config = config_from_dict({"verify": {"command": command, "max_fix_rounds": 0, "timeout_seconds": 1}})
    orch.verifier = Verifier(orch.config.verify, SubprocessRunner())
    assert orch.run().needs_human == ["a"]
    assert "timed out" in orch.state.get("a").error


def test_fix_prompt_restates_the_task_without_a_session(repo):
    def no_session_worker(prompt, cwd):
        (cwd / "bad.txt").write_text("x")
        return "done"

    orch, fake, _ = build(repo, [no_session_worker, remove("bad.txt"), review(True)])
    orch.state.update("a", session_id=None)
    original = orch.agent.run

    def run_without_session(*args, **kwargs):
        result = original(*args, **kwargs)
        return type(result)(**{**result.__dict__, "session_id": None})

    orch.agent.run = run_without_session
    assert orch.run().ok
    assert "The task was:" in fake.claude_calls[1]["prompt"]


def test_reports_written_by_the_agent_are_not_committed(repo):
    command = [sys.executable, "-c",
               "import pathlib, sys; pathlib.Path('report.xml').write_text('r'); "
               "sys.exit(1 if pathlib.Path('bad.txt').exists() else 0)"]

    def fix_and_run_tests(prompt, cwd):
        (cwd / "bad.txt").unlink()
        (cwd / "report.xml").write_text("left by the agent's own test run")
        return "fixed"

    orch, _, _ = build(repo, [write("bad.txt"), fix_and_run_tests, review(True)], command=command)
    assert orch.run().ok
    files = git(repo, "ls-tree", "-r", "--name-only", "ccorch/a")
    assert "report.xml" not in files


def test_commands_that_change_tracked_files_are_reverted_with_a_warning(repo):
    messages = []
    command = [sys.executable, "-c", "import pathlib; pathlib.Path('a.txt').write_text('formatted')"]
    orch, _, _ = build(repo, [write("a.txt", "original"), review(True)], command=command)
    orch.log = messages.append
    assert orch.run().ok
    assert any("changed tracked files" in m and "a.txt" in m for m in messages)
    assert git(repo, "show", "ccorch/a:a.txt") == "original"


def test_rerun_after_needs_human_verifies_again(repo):
    orch, fake, _ = build(repo, [write("bad.txt")], max_fix_rounds=0)
    assert orch.run().needs_human == ["a"]
    worktree = Path(orch.state.get("a").worktree)
    # a person fixes it and commits in the worktree
    git(worktree, "rm", "-q", "bad.txt")
    git(worktree, "commit", "-q", "-m", "human fix")
    orch2, fake2, _ = build(repo, [review(True)], max_fix_rounds=0)
    assert orch2.run(only=["a"]).ok
    assert orch2.state.get("a").verify_passed is True
