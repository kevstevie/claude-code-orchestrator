import json

from ccorch.agent import ClaudeAgent
from ccorch.config import AgentConfig, ReviewConfig
from ccorch.planner import PLAN_LOG_ID, Planner
from ccorch.review import Reviewer
from ccorch.runlog import RunRecorder
from ccorch.tasks import Task

from fakes import FakeRunner, claude_json


def read(path):
    return json.loads(path.read_text())


def test_record_numbers_runs_per_task(tmp_path):
    rec = RunRecorder(tmp_path / "logs")
    first = rec.record("a", "worker", {"ok": True})
    second = rec.record("a", "review", {"ok": False})
    other = rec.record("b", "worker", {"ok": True})
    assert first.name == "001-worker.json"
    assert second.name == "002-review.json"
    assert other == tmp_path / "logs" / "b" / "001-worker.json"
    data = read(second)
    assert data["task"] == "a" and data["kind"] == "review" and data["ok"] is False
    assert "recorded_at" in data
    assert not list((tmp_path / "logs" / "a").glob("*.tmp"))


def test_record_failure_is_swallowed(tmp_path, capsys):
    blocker = tmp_path / "logs"
    blocker.write_text("not a directory")
    rec = RunRecorder(blocker)
    assert rec.record("a", "worker", {}) is None
    assert rec.record("a", "worker", {}) is None
    err = capsys.readouterr().err
    assert err.count("could not write run log") == 1


def test_names_are_made_safe(tmp_path):
    rec = RunRecorder(tmp_path)
    path = rec.record("../../etc", "Verify Fix", {})
    assert path.parent.parent == tmp_path
    assert path.name == "001-verify-fix.json"


def test_agent_records_labelled_runs(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(result="did it", cost=0.3, session_id="s9")))
    rec = RunRecorder(tmp_path / "logs")
    agent = ClaudeAgent(AgentConfig(), runner, recorder=rec)
    agent.run("the prompt", cwd=tmp_path, label=("a", "worker"), resume="s1")
    agent.run("unlabelled", cwd=tmp_path)
    files = sorted((tmp_path / "logs").rglob("*.json"))
    assert [f.name for f in files] == ["001-worker.json"]
    data = read(files[0])
    assert data["prompt"] == "the prompt"
    assert data["result"] == "did it"
    assert data["ok"] is True and data["cost_usd"] == 0.3 and data["session_id"] == "s9"
    assert "--resume" in data["args"]
    assert data["cwd"] == str(tmp_path)
    assert isinstance(data["duration_seconds"], float)


def test_agent_records_failed_runs(tmp_path):
    runner = FakeRunner(lambda args, cwd, input: (1, "", "not logged in"))
    rec = RunRecorder(tmp_path)
    result = ClaudeAgent(AgentConfig(), runner, recorder=rec).run("p", cwd=tmp_path, label=("a", "worker"))
    assert not result.ok
    data = read(tmp_path / "a" / "001-worker.json")
    assert data["ok"] is False and data["error"]


def test_reviewer_and_planner_label_their_runs(tmp_path):
    verdict = '```json\n{"approved": true, "summary": "fine", "comments": []}\n```'
    plan = '```json\n{"goal": "g", "tasks": [{"id": "x", "title": "X", "prompt": "do x"}]}\n```'
    replies = iter([verdict, plan])
    runner = FakeRunner(lambda args, cwd, input: (0, claude_json(result=next(replies))))
    agent = ClaudeAgent(AgentConfig(), runner, recorder=RunRecorder(tmp_path / "logs"))
    Reviewer(ReviewConfig(), agent).review(Task(id="a", title="A", prompt="p"), "diff", cwd=tmp_path)
    Planner(agent).plan("g", cwd=tmp_path)
    assert (tmp_path / "logs" / "a" / "001-review.json").exists()
    assert (tmp_path / "logs" / PLAN_LOG_ID / "001-plan.json").exists()
