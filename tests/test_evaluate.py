import json
import shutil
import sys
import tempfile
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


def hidden_files_on_disk(*roots):
    """Every copy of the hidden test that an agent with a shell could find."""
    found = list(Path(tempfile.gettempdir()).glob("ccorch-*/**/test_calc.py"))
    for root in roots:
        if Path(root).exists():
            found += list(Path(root).rglob("test_calc.py"))
    return found


def solver(code=GOOD, seen=None, leaks=None, results=None):
    """A fake claude that approves reviews and otherwise writes calc.py."""
    def behaviour(task_id, prompt, cwd, args):
        if prompt.startswith("You are reviewing"):
            return '```json\n{"approved": true, "summary": "ok", "comments": []}\n```'
        if seen is not None:
            seen.append(sorted(p.name for p in Path(cwd).iterdir()))
        if leaks is not None:
            leaks.extend(hidden_files_on_disk(results or cwd))
        Path(cwd, "calc.py").write_text(code)
        return "done"
    return behaviour


def settings(tmp_path, behaviour, **config):
    fake = FakeClaude(SubprocessRunner(), behaviour, usage=USAGE)
    s = EvalSettings(config=config_from_dict(config), results_dir=tmp_path / "results", runner=fake,
                     trial_budget_usd=5.0, log=lambda m: None)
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
    seen, leaks = [], []
    s, fake = settings(tmp_path, solver(seen=seen, leaks=leaks, results=tmp_path / "results"))
    conditions = [parse_condition(n) for n in ("baseline", "harness", "harness+verify+review", "harness+fresh")]
    out = tmp_path / "results.jsonl"
    results = run_eval([case], conditions, 2, s, out)
    assert [r.passed for r in results] == [True] * 8, [(r.error, r.infra_error) for r in results]
    assert all(r.passed_all_work for r in results)
    assert len(seen) == 8 and all("test_calc.py" not in names for names in seen)
    # no later trial could find the hidden tests anywhere: not in archived trials, not in temp dirs
    assert leaks == [] and hidden_files_on_disk(tmp_path / "results") == []
    assert all(".." not in str(c["cwd"]) and "ccorch-trial-" in str(c["cwd"]) for c in fake.claude_calls)
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["condition"] for r in rows[:4]] == ["baseline", "harness", "harness+verify+review", "harness+fresh"]
    assert rows[4]["condition"] == "harness"  # the order rotates with each trial
    base, harness, full, _ = rows[:4]
    assert base["claude_runs"] == 1 and harness["claude_runs"] == 1 and full["claude_runs"] == 2
    assert full["input_tokens"] == 20 and full["cache_read_tokens"] == 140 and full["cache_hit_ratio"] == 0.7
    assert base["tasks_total"] == 1 and harness["tasks_succeeded"] == 1
    assert base["cost_usd"] == 0.01 and full["cost_usd"] == 0.02
    assert harness["lines_added"] == 1 and harness["lines_removed"] == 1
    assert base["check_exit"] == 0 and base["error"] is None and base["infra_error"] is None
    assert base["ccorch_version"] and base["run_id"] == "" and base["wall_seconds"] >= 0
    archived = Path(harness["trial_dir"])
    assert archived == tmp_path / "results" / "calc" / "harness" / "1"
    assert (archived / "check.log").exists() and (archived / "repo" / ".git").exists()
    assert list(Path(tempfile.gettempdir()).glob("ccorch-trial-*")) == [] or all(
        p.name not in {Path(r["trial_dir"]).name for r in rows} for p in Path(tempfile.gettempdir()).glob("ccorch-trial-*"))


def test_a_wrong_solution_fails(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    s, _ = settings(tmp_path, solver(code="def add(a, b):\n    return 1\n"))
    for name in ("baseline", "harness"):
        result = run_trial(case, parse_condition(name), 1, s)
        assert result.passed is False and result.check_exit == 1 and result.error is None
        assert result.infra_error is None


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
    assert [r.infra_error for r in results] == ["RuntimeError: boom"] * 2
    assert [r.claude_runs for r in results] == [0, 0] and all(r.trial_dir for r in results)
    assert len((tmp_path / "r.jsonl").read_text().splitlines()) == 2


def test_trial_budget_caps_each_condition(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    s, fake = settings(tmp_path, solver())
    s.trial_budget_usd = 2.5
    run_trial(case, parse_condition("baseline"), 1, s)
    args = fake.claude_calls[0]["args"]
    assert args[args.index("--max-budget-usd") + 1] == "2.5"
    from ccorch.evaluate import _trial_config
    config = _trial_config(case, parse_condition("harness"), s)
    assert config.max_total_cost_usd == 2.5 and config.agent.max_budget_usd == 2.5
    s2, _ = settings(tmp_path, solver(), agent={"max_budget_usd": 1.0})
    s2.trial_budget_usd = 2.5
    assert _trial_config(case, parse_condition("harness"), s2).agent.max_budget_usd == 1.0


def test_the_baseline_gets_every_tasks_time(tmp_path):
    case = load_case(make_case(tmp_path / "bench", plan=TWO_TASKS))
    s, fake = settings(tmp_path, solver(), agent={"timeout_seconds": 100})
    run_trial(case, parse_condition("baseline"), 1, s)
    assert fake.claude_calls[0]["timeout"] == 200


def test_work_that_stops_for_a_human_is_graded_both_ways(tmp_path):
    never = [sys.executable, "-c", "import sys; sys.exit(1)"]
    extra = f"visible_check = {never!r}\n".replace("'", '"')
    case = load_case(make_case(tmp_path / "bench", extra=extra))
    s, _ = settings(tmp_path, solver(), verify={"max_fix_rounds": 1})
    result = run_trial(case, parse_condition("harness+verify"), 1, s)
    assert result.tasks_needs_human == 1 and result.tasks_succeeded == 0
    assert result.passed is False and result.passed_all_work is True
    assert "need a human" in result.error and result.infra_error is None
    assert (Path(result.trial_dir) / "check-all-work.log").exists()


def test_a_multi_task_plan_under_verify_and_review(tmp_path):
    extra = f"visible_check = {VISIBLE!r}\n".replace("'", '"')
    case = load_case(make_case(tmp_path / "bench", plan=TWO_TASKS, extra=extra))

    def behaviour(task_id, prompt, cwd, args):
        if prompt.startswith("You are reviewing"):
            return '```json\n{"approved": true, "summary": "ok", "comments": []}\n```'
        path = Path(cwd, "calc.py")
        path.write_text(GOOD if task_id == "first" else path.read_text() + "\n# second\n")
        return "done"

    s, _ = settings(tmp_path, behaviour)
    result = run_trial(case, parse_condition("harness+verify+review"), 1, s)
    assert result.passed and result.passed_all_work and result.tasks_succeeded == 2
    assert result.claude_runs == 4 and result.error is None


def test_a_hidden_check_that_cannot_start_breaks_the_trial(tmp_path):
    case = load_case(make_case(tmp_path / "bench", check=["/no/such/checker"]))
    s, _ = settings(tmp_path, solver())
    result = run_trial(case, parse_condition("baseline"), 1, s)
    assert result.passed is False and result.infra_error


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
    (s.results_dir / "calc" / "baseline" / "2").mkdir(parents=True)
    s.log = lambda m: pytest.fail("no trial may start")
    with pytest.raises(BenchError, match="already exists"):
        run_eval([case], [parse_condition("baseline")], 2, s, tmp_path / "r.jsonl")


def test_an_unwritable_results_file_stops_before_any_run(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    s, fake = settings(tmp_path, solver())
    (tmp_path / "dir.jsonl").mkdir()
    with pytest.raises(BenchError, match="cannot append"):
        run_eval([case], [parse_condition("baseline")], 1, s, tmp_path / "dir.jsonl")
    assert fake.claude_calls == []


def test_preflight_rejects_a_missing_or_bad_budget_and_duplicates(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    s, _ = settings(tmp_path, solver())
    s.trial_budget_usd = float("nan")
    with pytest.raises(ConfigError, match="trial budget"):
        run_eval([case], [parse_condition("baseline")], 1, s, tmp_path / "r.jsonl")
    s.trial_budget_usd = 1.0
    with pytest.raises(ConfigError, match="listed twice"):
        run_eval([case], [parse_condition("baseline")] * 2, 1, s, tmp_path / "r.jsonl")


def test_schedule_interleaves_conditions():
    cases = ["a", "b"]
    conds = ["x", "y"]
    assert trial_schedule(cases, conds, 2)[:4] == [("a", "x", 1), ("a", "y", 1), ("a", "y", 2), ("a", "x", 2)]
    assert trial_schedule(cases, [], 2) == []


def test_cli_eval_run_dry_run_and_errors(tmp_path, capsys):
    make_case(tmp_path / "bench")
    bench = str(tmp_path / "bench")
    assert main(["eval", "run", bench, "--dry-run", "--conditions", "baseline,harness", "--trials", "2"]) == 0
    out = capsys.readouterr().out
    assert "4 trial(s): 1 case(s) x 2 condition(s) x 2" in out and "calc / harness / trial 2" in out
    assert main(["eval", "run", bench, "--dry-run", "--cases", "nope"]) == 2
    assert main(["eval", "run", bench, "--dry-run", "--conditions", "magic"]) == 2
    assert main(["eval", "run", bench, "--dry-run", "--trial-budget-usd", "-1"]) == 2
    assert main(["eval", "run", bench, "--dry-run", "--conditions", "baseline, baseline,harness"]) == 0
    assert "2 condition(s)" in capsys.readouterr().out
    assert main(["eval", "run", bench]) == 2
    assert "--trial-budget-usd is required" in capsys.readouterr().err


def test_cli_eval_run_records_results(tmp_path, capsys, monkeypatch):
    make_case(tmp_path / "bench")
    monkeypatch.chdir(tmp_path)

    def fake_runner():
        return FakeClaude(SubprocessRunner(), solver(), usage=USAGE)

    monkeypatch.setattr("ccorch.cli.SubprocessRunner", fake_runner)
    code = main(["eval", "run", "bench", "--conditions", "baseline", "--trials", "1",
                 "--trial-budget-usd", "1", "--out", "out/r.jsonl"])
    assert code == 0, capsys.readouterr()
    row = json.loads((tmp_path / "out" / "r.jsonl").read_text())
    assert row["passed"] and row["run_id"] and Path(row["trial_dir"]) == tmp_path / "out" / "r-trials" / "calc" / "baseline" / "1"
    assert f"ccorch eval report out/r.jsonl --run-id {row['run_id']}" in capsys.readouterr().out


def test_every_claude_run_in_a_trial_ignores_user_config(tmp_path):
    # user-level hooks and MCP servers can write files into the trial repo, which reviews then reject
    case = case_with_visible(tmp_path / "bench")
    s, fake = settings(tmp_path, solver(), agent={"isolated": False})
    for name in ("baseline", "harness+verify+review"):
        run_trial(case, parse_condition(name), 1, s)
    prompts = [call["prompt"] for call in fake.claude_calls]
    assert any(p.startswith("You are reviewing") for p in prompts) and len(prompts) >= 3
    for call in fake.claude_calls:
        args = call["args"]
        assert args[args.index("--setting-sources") + 1] == "project,local"
        assert "--strict-mcp-config" in args
