import json

import pytest

from ccorch.agent import ClaudeAgent
from ccorch.cli import main
from ccorch.config import AgentConfig
from ccorch.planner import Planner, parse_plan
from ccorch.tasks import PlanError, load_plan

from fakes import FakeRunner, claude_json

PLAN = {
    "goal": "Add greeting",
    "tasks": [
        {"id": "lib", "title": "Add lib", "prompt": "write greet()", "acceptance": ["tests pass"]},
        {"id": "cli", "title": "Add CLI", "prompt": "wrap greet()", "depends_on": ["lib"]},
    ],
}


def fenced(data):
    return "Here is the plan.\n```json\n" + json.dumps(data) + "\n```\nDone."


def test_parse_plan_from_fenced_or_bare_json():
    assert parse_plan(fenced(PLAN), "g", 8).ids == ["lib", "cli"]
    assert parse_plan("intro " + json.dumps(PLAN), "g", 8).goal == "Add greeting"
    no_goal = {"tasks": PLAN["tasks"]}
    assert parse_plan(fenced(no_goal), "fallback goal", 8).goal == "fallback goal"


def test_parse_plan_rejects_bad_output():
    with pytest.raises(PlanError, match="did not return"):
        parse_plan("I could not do it", "g", 8)
    with pytest.raises(PlanError, match="limit 1"):
        parse_plan(fenced(PLAN), "g", 1)
    cyclic = {"tasks": [{"id": "a", "title": "A", "prompt": "p", "depends_on": ["a"]}]}
    with pytest.raises(PlanError, match="itself"):
        parse_plan(fenced(cyclic), "g", 8)


def test_parse_plan_is_lenient_with_model_output():
    messy = {"tasks": [
        {"id": "Add Lib!", "title": "Lib", "prompt": "p", "estimate": "2h"},
        {"id": "add_cli", "title": "CLI", "prompt": "p", "depends_on": ["Add Lib!", "add lib"]},
    ]}
    plan = parse_plan(fenced(messy), "g", 8)
    assert plan.ids == ["add-lib", "add-cli"]
    assert plan.tasks[1].depends_on == ("add-lib",)


def test_parse_plan_uses_the_final_plan_only():
    example = fenced({"tasks": [{"id": "example", "title": "E", "prompt": "p"}]})
    broken = "\n```json\n{\"tasks\": [\n```"
    with pytest.raises(PlanError, match="did not return") as info:
        parse_plan(example + broken, "g", 8)
    assert "example" in info.value.raw


def test_planner_runs_read_only(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(result=fenced(PLAN), cost=0.3)))
    plan, cost = Planner(ClaudeAgent(AgentConfig(), runner)).plan("Add greeting", tmp_path, max_tasks=5)
    assert plan.ids == ["lib", "cli"] and cost == 0.3
    args = runner.calls[0]["args"]
    assert args[args.index("--permission-mode") + 1] == "plan"
    assert "Edit" not in args[args.index("--allowedTools") + 1]
    assert args[args.index("--disallowedTools") + 1] == "Edit,Write,NotebookEdit,Bash"
    assert "at most 5 tasks" in runner.calls[0]["input"]


def test_planner_failure(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (1, claude_json(result="nope", is_error=True)))
    with pytest.raises(PlanError, match="planner run failed"):
        Planner(ClaudeAgent(AgentConfig(), runner)).plan("g", tmp_path)


def test_plan_command_writes_plan(repo, monkeypatch, capsys):
    import sys

    fake = repo.parent / "fake_planner.py"
    fake.write_text(
        "import json\n"
        f"plan = {json.dumps(PLAN)!r}\n"
        "print(json.dumps({'type':'result','is_error':False,'result':'```json\\n'+plan+'\\n```',"
        "'session_id':'s','total_cost_usd':0.1,'num_turns':1}))\n"
    )
    config = repo.parent / "orchestrator.toml"
    config.write_text(f'[agent]\ncommand = ["{sys.executable}", "{fake}"]\n')
    monkeypatch.chdir(repo)
    out = repo.parent / "plan.json"
    assert main(["-c", str(config), "plan", "Add greeting", "-o", str(out)]) == 0
    assert load_plan(out).ids == ["lib", "cli"]
    assert "cli: Add CLI  (after: lib)" in capsys.readouterr().out
    assert main(["-c", str(config), "plan", "again", "-o", str(out)]) == 1


def test_plan_command_checks_before_the_paid_run(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    assert main(["plan", "g", "-o", str(repo.parent / "plan.toml")]) == 1
    assert "must end in .json" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["plan", "g", "--max-tasks", "0"])


def test_plan_command_saves_unusable_output(repo, monkeypatch, capsys):
    import sys

    fake = repo.parent / "fake_planner.py"
    fake.write_text(
        "import json\n"
        "print(json.dumps({'type':'result','is_error':False,'result':'no plan, sorry',"
        "'session_id':'s','total_cost_usd':0.1,'num_turns':1}))\n"
    )
    config = repo.parent / "orchestrator.toml"
    config.write_text(f'[agent]\ncommand = ["{sys.executable}", "{fake}"]\n')
    monkeypatch.chdir(repo)
    out = repo.parent / "plan.json"
    assert main(["-c", str(config), "plan", "g", "-o", str(out)]) == 2
    assert not out.exists()
    assert (repo / ".ccorch" / "planner-output.txt").read_text() == "no plan, sorry"
