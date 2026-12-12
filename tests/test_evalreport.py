import json

import pytest

from ccorch.cli import main
from ccorch.evalreport import ResultsError, build_report, compare, load_results, render_markdown


def row(case, condition, trial, passed, cost=1.0, seconds=60.0, run="r1", **extra):
    data = {
        "case": case, "condition": condition, "trial": trial, "passed": passed, "cost_usd": cost,
        "wall_seconds": seconds, "claude_runs": 1, "input_tokens": 10, "cache_write_tokens": 20,
        "cache_read_tokens": 70, "tasks_needs_human": 0, "infra_error": None, "run_id": run,
        "model": "m", "ccorch_version": "0.4.0",
    }
    data.update(extra)
    return data


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def sample():
    rows = []
    for case in ("a", "b"):
        for t in range(1, 7):
            rows.append(row(case, "baseline", t, passed=t <= 3, cost=1.0, seconds=60))
            rows.append(row(case, "harness", t, passed=True, cost=2.0, seconds=90,
                            passed_all_work=True, tasks_needs_human=0))
    return rows


def test_summaries_by_condition_and_case():
    report = build_report(sample())
    base, harness = report["conditions"]["baseline"], report["conditions"]["harness"]
    assert list(report["conditions"]) == ["baseline", "harness"]
    assert base["n"] == 12 and base["pass_rate"] == 0.5 and harness["pass_rate"] == 1.0
    assert base["mean_cost_usd"] == 1.0 and base["cost_per_pass_usd"] == 2.0 and harness["cost_per_pass_usd"] == 2.0
    assert base["broken"] == 0 and base["unpaired"] == 0
    assert base["cache_hit_ratio"] == 0.7 and base["mean_claude_runs"] == 1.0
    assert report["cases"]["a"]["baseline"]["n"] == 6
    assert base["pass_rate_all_work"] == 0.5  # old rows without the field fall back to passed


def test_paired_difference_with_a_bootstrap_interval():
    report = build_report(sample())
    (comp,) = report["comparisons"]
    assert comp["condition"] == "harness" and comp["pairs"] == 12 and comp["cases"] == 2
    d = comp["diffs"]
    assert d["pass_rate"]["mean"] == pytest.approx(0.5)
    assert 0 < d["pass_rate"]["low"] <= 0.5 <= d["pass_rate"]["high"] <= 1
    assert d["cost_usd"] == {"mean": 1.0, "low": 1.0, "high": 1.0}
    assert d["seconds"]["mean"] == 30.0
    assert compare(sample(), "baseline", "harness").diffs == compare(sample(), "baseline", "harness").diffs  # seeded


def test_only_matching_trials_are_paired():
    rows = [row("a", "baseline", 1, True), row("a", "harness", 1, False),
            row("a", "harness", 2, True),  # no baseline partner
            row("a", "baseline", 1, False, run="r2"), row("a", "harness", 1, True, run="r2")]
    (comp,) = build_report(rows)["comparisons"]
    assert comp["pairs"] == 2 and comp["diffs"]["pass_rate"]["mean"] == 0.0


def test_unpaired_and_broken_trials_are_counted_per_condition():
    rows = []
    for t in range(1, 5):
        hard = t > 2
        rows.append(row("a", "baseline", t, passed=not hard))
        rows.append(row("a", "harness", t, passed=True, infra_error="OSError: boom" if hard else None))
    report = build_report(rows)
    base, harness = report["conditions"]["baseline"], report["conditions"]["harness"]
    assert harness["n"] == 2 and harness["broken"] == 2 and base["unpaired"] == 2 and harness["unpaired"] == 0
    assert report["comparisons"][0]["diffs"]["pass_rate"]["mean"] == 0.0  # only the paired trials
    assert any("baseline: 2 trial(s) have no partner" in w for w in report["warnings"])


def test_duplicate_rows_are_left_out_once():
    report = build_report(sample() + sample())
    assert report["trials"] == 24 and report["conditions"]["baseline"]["n"] == 12
    assert any(w.startswith("24 duplicate row(s)") for w in report["warnings"])


def test_few_cases_and_several_runs_are_warned_about():
    rows = [row("a", c, t, True, run=r) for r in ("r1", "r2") for t in range(1, 7) for c in ("baseline", "harness")]
    warnings = build_report(rows)["warnings"]
    assert any("only 1 case(s)" in w for w in warnings) and any("from 2 runs" in w for w in warnings)
    assert "runs: r1, r2" in render_markdown(build_report(rows))


def test_an_all_broken_file_reports_without_crashing():
    rows = [row("a", c, 1, False, infra_error="x") for c in ("baseline", "harness")]
    report = build_report(rows)
    assert report["conditions"]["baseline"]["broken"] == 1 and report["comparisons"] == []
    assert "| baseline | 0 | 1 | - |" in render_markdown(report)


def test_per_case_tables_put_the_baseline_first():
    rows = [row("a", "harness", 1, True), row("a", "baseline", 1, True)]
    assert list(build_report(rows)["cases"]["a"]) == ["baseline", "harness"]


def test_pipes_in_names_are_escaped():
    text = render_markdown(build_report([row("a|b", "baseline", 1, True)]))
    assert "### a\\|b" in text and "| baseline |" in text


def test_broken_trials_are_left_out_and_warned_about():
    rows = sample() + [row("a", "harness", 9, False, infra_error="OSError: disk full", cost=5.0)]
    report = build_report(rows)
    assert report["broken_trials"] == 1 and report["conditions"]["harness"]["n"] == 12
    assert any("infra_error" in w for w in report["warnings"])


def test_warnings_for_few_pairs_mixed_models_and_no_baseline():
    rows = [row("a", "baseline", 1, True, model="x"), row("a", "harness", 1, True, model="y")]
    warnings = build_report(rows)["warnings"]
    assert any("only 1 paired" in w for w in warnings) and any("mix models" in w for w in warnings)
    no_base = build_report([row("a", "harness", 1, True)])
    assert no_base["comparisons"] == [] and any("nothing to compare" in w for w in no_base["warnings"])


def test_missing_numbers_are_left_out_of_the_means():
    rows = [row("a", "baseline", 1, True, cost=None, seconds="x", cache_read_tokens=True),
            row("a", "baseline", 2, "false", cost=3.0, seconds=30)]
    report = build_report(rows)
    s = report["conditions"]["baseline"]
    assert s["mean_cost_usd"] == 3.0 and s["mean_seconds"] == 30 and s["cost_per_pass_usd"] is None
    assert s["pass_rate"] == 0.5  # only a real true is a pass
    assert s["cache_hit_ratio"] == pytest.approx(70 / 130)  # a non-number token count is 0
    assert any("2 cost or time value(s) are missing" in w for w in report["warnings"])


def test_load_results(tmp_path):
    path = write(tmp_path / "r.jsonl", sample())
    path.write_text(path.read_text() + "\n")
    assert len(load_results([path])) == 24 and load_results([path], run_id="nope") == []
    (tmp_path / "bad.jsonl").write_text('{"case": "a"}\n')
    with pytest.raises(ResultsError, match="bad.jsonl:1"):
        load_results([tmp_path / "bad.jsonl"])
    (tmp_path / "junk.jsonl").write_text("not json\n" + json.dumps(row("a", "baseline", 1, True)) + "\n")
    with pytest.raises(ResultsError, match="junk.jsonl:1: not a JSON line"):
        load_results([tmp_path / "junk.jsonl"])
    with pytest.raises(ResultsError, match="cannot read"):
        load_results([tmp_path / "missing.jsonl"])
    (tmp_path / "bin.jsonl").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ResultsError, match="cannot read"):
        load_results([tmp_path / "bin.jsonl"])
    (tmp_path / "types.jsonl").write_text(json.dumps(row("a", ["x"], 1, True)) + "\n")
    with pytest.raises(ResultsError, match="must be strings"):
        load_results([tmp_path / "types.jsonl"])
    cut = tmp_path / "cut.jsonl"
    cut.write_text(json.dumps(row("a", "baseline", 1, True)) + "\n" + '{"case": "a", "cond')
    notes = []
    assert len(load_results([cut], warnings=notes)) == 1 and "cut-off last line" in notes[0]
    middle = tmp_path / "middle.jsonl"
    middle.write_text('{"case": "a", "cond\n' + json.dumps(row("a", "baseline", 1, True)) + "\n")
    with pytest.raises(ResultsError, match="middle.jsonl:1"):
        load_results([middle])


def test_markdown():
    text = render_markdown(build_report(sample()))
    assert "| baseline | 12 | 0 | 50% | 50% | 0% | $1.00 | 60s | 1.0 | 70% | $2.00 |" in text
    assert "| harness | 12 | 2 | +50 pts (" in text and "| +$1.00 (+$1.00 to +$1.00) | +30s" in text
    assert "### a" in text and "runs: r1" in text
    assert "## Warnings" in text and "only 2 case(s)" in text


def test_cli_report(tmp_path, capsys):
    path = write(tmp_path / "r.jsonl", sample())
    assert main(["eval", "report", str(path)]) == 0
    assert "## Against baseline" in capsys.readouterr().out
    assert main(["eval", "report", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["conditions"]["harness"]["pass_rate"] == 1.0
    assert main(["eval", "report", str(path), "--run-id", "nope"]) == 2
    assert main(["eval", "report", str(tmp_path / "missing.jsonl")]) == 2
    assert main(["eval", "report", str(path), "--baseline", "harness"]) == 0
    assert "## Against harness" in capsys.readouterr().out
