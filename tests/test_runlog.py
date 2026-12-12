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


def test_numbers_continue_after_gaps_and_never_overwrite(tmp_path):
    rec = RunRecorder(tmp_path)
    for kind in ("worker", "review", "fix"):
        rec.record("a", kind, {})
    (tmp_path / "a" / "001-worker.json").unlink()
    path = rec.record("a", "review", {})
    assert path.name == "004-review.json"
    assert read(tmp_path / "a" / "003-fix.json")["kind"] == "fix"


def test_a_taken_number_is_skipped(tmp_path, monkeypatch):
    import ccorch.runlog as runlog

    rec = RunRecorder(tmp_path)
    rec.record("a", "worker", {"n": 1})
    # another process claimed 002 between our directory listing and our write
    monkeypatch.setattr(runlog, "_next_number", lambda directory: 1)
    path = rec.record("a", "review", {"n": 2})
    assert path.name == "002-review.json"
    assert read(tmp_path / "a" / "001-worker.json")["n"] == 1


def test_parallel_records_get_distinct_numbers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    rec = RunRecorder(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(lambda i: rec.record("a", "worker", {"i": i}), range(40)))
    assert len({p.name for p in paths}) == 40
    assert sorted(read(p)["i"] for p in paths) == list(range(40))
    assert not list((tmp_path / "a").glob("*.tmp"))


def test_unencodable_text_does_not_fail_the_run(tmp_path, capsys):
    rec = RunRecorder(tmp_path)
    path = rec.record("a", "worker", {"result": "cut \ud83d here", "big": object()})
    assert path is not None
    assert "cut" in path.read_text(encoding="utf-8")
    assert capsys.readouterr().err == ""


def test_unexpected_errors_are_swallowed(tmp_path, monkeypatch, capsys):
    import ccorch.runlog as runlog

    def boom(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(runlog, "_now", boom)
    assert RunRecorder(tmp_path).record("a", "worker", {}) is None
    assert "boom" in capsys.readouterr().err


def test_log_root_is_git_ignored(tmp_path):
    rec = RunRecorder(tmp_path / "logs")
    rec.record("_plan", "plan", {})
    assert (tmp_path / "logs" / ".gitignore").read_text().strip().endswith("*")


def test_failed_run_keeps_raw_and_stderr(tmp_path):
    payload = claude_json(result="", is_error=True, subtype="error_max_turns", permission_denials=["Bash"])
    runner = FakeRunner(lambda args, cwd, input: (1, payload, "something on stderr"))
    ClaudeAgent(AgentConfig(), runner, recorder=RunRecorder(tmp_path)).run("p", cwd=tmp_path, label=("a", "worker"))
    data = read(tmp_path / "a" / "001-worker.json")
    assert data["raw"]["subtype"] == "error_max_turns"
    assert data["raw"]["permission_denials"] == ["Bash"]
    assert "result" not in data["raw"]
    assert data["stderr_tail"] == "something on stderr"
    assert data["exit_code"] == 1
