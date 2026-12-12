"""End-to-end run with the real `claude` CLI.

Skipped unless CCORCH_E2E=1, because it uses your Claude Code login and costs money (a few cents:
one small task, one review, each capped by agent.max_budget_usd). It never talks to GitHub.

    CCORCH_E2E=1 python3 -m pytest -m e2e -v
"""

import os
import shutil
import sys

import pytest

from ccorch.cli import main
from ccorch.state import StateStore, TaskStatus

from conftest import git

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get("CCORCH_E2E") != "1", reason="set CCORCH_E2E=1 to run against the real claude CLI"),
    pytest.mark.skipif(shutil.which("claude") is None, reason="claude CLI not on PATH"),
]

PLAN = """\
goal = "Smoke test for claude-code-orchestrator"

[[tasks]]
id = "hello"
title = "Add hello.txt"
prompt = "Create a file named hello.txt in the repository root whose only content is the line: hello from ccorch"
acceptance = ["hello.txt exists and contains exactly 'hello from ccorch'"]
"""

CONFIG = """\
max_parallel = 1

[agent]
max_budget_usd = {budget}
timeout_seconds = 600

[review]
max_fix_rounds = 1
"""


def test_one_task_with_review_against_the_real_cli(repo, monkeypatch, capsys):
    budget = float(os.environ.get("CCORCH_E2E_BUDGET_USD", "0.5"))
    (repo / "plan.toml").write_text(PLAN)
    (repo / "orchestrator.toml").write_text(CONFIG.format(budget=budget))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add plan and config")
    monkeypatch.chdir(repo)

    code = main(["run", "plan.toml"])
    output = capsys.readouterr().out
    sys.stdout.write(output)  # visible with -s, useful when the run fails

    state = StateStore(repo / ".ccorch" / "state.json").get("hello")
    assert code == 0, f"run failed: {state.status.value}: {state.error}"
    assert state.status is TaskStatus.SUCCEEDED and state.review_approved is True
    assert state.cost_usd > 0 and state.session_id
    content = git(repo, "show", "ccorch/hello:hello.txt")
    assert "hello from ccorch" in content
    # the main checkout is untouched
    assert not (repo / "hello.txt").exists()
