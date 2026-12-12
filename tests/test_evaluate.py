import json
import shutil
import sys
from pathlib import Path

import pytest

from ccorch.bench import BenchError, load_case
from ccorch.cli import main
from ccorch.config import ConfigError, config_from_dict
from ccorch.evaluate import (
    EvalSettings, baseline_prompt, harness_plan, parse_condition, run_eval, run_trial, trial_schedule,
)
from ccorch.proc import SubprocessRunner

from fakes import FakeClaude
from test_bench import CHECK, make_case

USAGE = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 70}
GOOD = "def add(a, b):\n    return a + b\n"
VISIBLE = [sys.executable, "-c", "import calc"]
TWO_TASKS = '''goal = "two things"

[[tasks]]
id = "first"
title = "First"
prompt = "Do the first thing."

[[tasks]]
id = "second"
title = "Second"
prompt = "Do the second thing."
depends_on = ["first"]
acceptance = ["it works"]
'''


@pytest.fixture(autouse=True)
def claude_on_path(monkeypatch):
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/bin/claude" if name == "claude" else real(name, *a, **k))


def solver(code=GOOD, seen=None):
    """A fake claude that approves reviews and otherwise writes calc.py."""
    def behaviour(task_id, prompt, cwd, args):
        if prompt.startswith("You are reviewing"):
            return '```json\n{"approved": true, "summary": "ok", "comments": []}\n```'
        if seen is not None:
            seen.append(sorted(p.name for p in Path(cwd).iterdir()))
        Path(cwd, "calc.py").write_text(code)
        return "done"
    return behaviour


def settings(tmp_path, behaviour, **config):
    fake = FakeClaude(SubprocessRunner(), behaviour, usage=USAGE)
    s = EvalSettings(config=config_from_dict(config), workdir=tmp_path / "work", runner=fake, log=lambda m: None)
    return s, fake


def case_with_visible(root, **kw):
    extra = f"visible_check = {VISIBLE!r}\n".replace("'", '"')
    return load_case(make_case(root, extra=extra, **kw))


def test_conditions():
    assert parse_condition("baseline").harness is False
    c = parse_condition("harness+verify+review+fresh")
    assert (c.harness, c.verify, c.review, c.resume) == (True, True, True, False)
    assert parse_condition(" harness ").resume is True
    for bad in ("baseline+fresh", "harness+review+verify", "nope", ""):
        with pytest.raises(ConfigError, match="unknown condition"):
            parse_condition(bad)


def test_prompts_carry_the_same_information(tmp_path):
    case = case_with_visible(tmp_path / "bench", plan=TWO_TASKS)
    text = baseline_prompt(case)
    assert text.index("## Task first: First") < text.index("## Task second: Second")
    assert "Depends on: first" in text and "- it works" in text and "Overall project goal: two things" in text
    assert "You can check your work by running" in text and "import calc" in text
    plan = harness_plan(case)
    assert all("You can check your work by running" in t.prompt for t in plan.tasks)
    assert harness_plan(load_case(make_case(tmp_path / "plain"))) is not None


def test_every_condition_is_graded_on_the_hidden_tests(tmp_path):
    case = case_with_visible(tmp_path / "bench")
    seen = []
    s, fake = settings(tmp_path, solver(seen=seen))
    conditions = [parse_condition(n) for n in ("baseline", "harness", "harness+verify+review", "harness+fresh")]
    out = tmp_path / "results.jsonl"
    results = run_eval([case], conditions, 1, s, out)
    assert [r.passed for r in results] == [True, True, True, True], [r.error for r in results]
    assert len(seen) == 4 and all("test_calc.py" not in names for names in seen)  # hidden tests never seen
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["condition"] for r in rows] == ["baseline", "harness", "harness+verify+review", "harness+fresh"]
    base, harness, full, _ = rows
    assert base["claude_runs"] == 1 and harness["claude_runs"] == 1 and full["claude_runs"] == 2
    assert full["input_tokens"] == 20 and full["cache_read_tokens"] == 140 and full["cache_hit_ratio"] == 0.7
    assert base["tasks_total"] == 1 and harness["tasks_succeeded"] == 1
    assert base["cost_usd"] == 0.01 and full["cost_usd"] == 0.02
    assert harness["lines_added"] == 1 and harness["lines_removed"] == 1
    assert base["check_exit"] == 0 and base["error"] is None and base["ccorch_version"]
    assert (Path(harness["trial_dir"]) / "check.log").exists()


def test_a_wrong_solution_fails(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    s, _ = settings(tmp_path, solver(code="def add(a, b):\n    return 1\n"))
    for name in ("baseline", "harness"):
        result = run_trial(case, parse_condition(name), 1, s)
        assert result.passed is False and result.check_exit == 1 and result.error is None


def test_a_merge_conflict_fails_the_trial(tmp_path):
    plan = TWO_TASKS.replace('depends_on = ["first"]\n', "")
    case = load_case(make_case(tmp_path / "bench", plan=plan))

    def behaviour(task_id, prompt, cwd, args):
        Path(cwd, "calc.py").write_text(f"# {task_id}\n" + GOOD)
        return "done"

    s, _ = settings(tmp_path, behaviour)
    result = run_trial(case, parse_condition("harness"), 1, s)
    assert result.tasks_succeeded == 2
    assert result.merge_conflict == "second" and result.passed is False and result.check_exit is None


def test_dependent_tasks_merge_cleanly(tmp_path):
    case = load_case(make_case(tmp_path / "bench", plan=TWO_TASKS))

    def behaviour(task_id, prompt, cwd, args):
        path = Path(cwd, "calc.py")
        path.write_text(GOOD if task_id == "first" else path.read_text() + "\n# second\n")
        return "done"

    s, _ = settings(tmp_path, behaviour)
    result = run_trial(case, parse_condition("harness"), 1, s)
    assert result.passed and result.merge_conflict is None and result.tasks_succeeded == 2


def test_a_failed_baseline_run_is_still_graded(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))

    def behaviour(task_id, prompt, cwd, args):
        Path(cwd, "calc.py").write_text(GOOD)
        return False, "ran out of budget"

    s, _ = settings(tmp_path, behaviour)
    result = run_trial(case, parse_condition("baseline"), 1, s)
    assert result.passed and "the baseline run failed" in result.error


def test_a_crash_is_recorded_and_the_eval_goes_on(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))

    def behaviour(task_id, prompt, cwd, args):
        raise RuntimeError("boom")

    s, _ = settings(tmp_path, behaviour)
    results = run_eval([case], [parse_condition("baseline")], 2, s, tmp_path / "r.jsonl")
    assert [r.error for r in results] == ["RuntimeError: boom"] * 2
    assert len((tmp_path / "r.jsonl").read_text().splitlines()) == 2


def test_trial_budget_caps_each_condition(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    s, fake = settings(tmp_path, solver())
    s.trial_budget_usd = 2.5
    run_trial(case, parse_condition("baseline"), 1, s)
    args = fake.claude_calls[0]["args"]
    assert args[args.index("--max-budget-usd") + 1] == "2.5"
    from ccorch.evaluate import _trial_config
    assert _trial_config(case, parse_condition("harness"), s).max_total_cost_usd == 2.5


def test_preflight_stops_before_any_run(tmp_path, monkeypatch):
    case = load_case(make_case(tmp_path / "bench"))
    s, fake = settings(tmp_path, solver())
    with pytest.raises(ConfigError, match="visible_check, which these cases lack: calc"):
        run_eval([case], [parse_condition("harness+verify")], 1, s, tmp_path / "r.jsonl")
    s2, _ = settings(tmp_path, solver(), agent={"command": ["no-such-claude-xyz"]})
    with pytest.raises(ConfigError, match="was not found on PATH"):
        run_eval([case], [parse_condition("baseline")], 1, s2, tmp_path / "r.jsonl")
    assert fake.claude_calls == [] and not (tmp_path / "r.jsonl").exists()


def test_an_existing_trial_directory_is_not_reused(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    s, _ = settings(tmp_path, solver())
    (s.workdir / "calc" / "baseline" / "1").mkdir(parents=True)
    with pytest.raises(BenchError, match="already exists"):
        run_eval([case], [parse_condition("baseline")], 1, s, tmp_path / "r.jsonl")


def test_schedule_interleaves_conditions():
    cases = ["a", "b"]
    conds = ["x", "y"]
    assert trial_schedule(cases, conds, 2)[:4] == [("a", "x", 1), ("a", "y", 1), ("a", "x", 2), ("a", "y", 2)]


def test_cli_eval_run_dry_run_and_errors(tmp_path, capsys):
    make_case(tmp_path / "bench")
    bench = str(tmp_path / "bench")
    assert main(["eval", "run", bench, "--dry-run", "--conditions", "baseline,harness", "--trials", "2"]) == 0
    out = capsys.readouterr().out
    assert "4 trial(s): 1 case(s) x 2 condition(s) x 2" in out and "calc / harness / trial 2" in out
    assert main(["eval", "run", bench, "--dry-run", "--cases", "nope"]) == 2
    assert main(["eval", "run", bench, "--dry-run", "--conditions", "magic"]) == 2
    assert main(["eval", "run", bench, "--dry-run", "--trial-budget-usd", "-1"]) == 2
