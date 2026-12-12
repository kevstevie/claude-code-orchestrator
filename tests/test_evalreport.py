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


def test_bad_numbers_count_as_zero():
    report = build_report([row("a", "baseline", 1, True, cost=None, seconds="x", cache_read_tokens=True)])
    s = report["conditions"]["baseline"]
    assert s["mean_cost_usd"] == 0 and s["mean_seconds"] == 0 and s["cost_per_pass_usd"] == 0
    assert s["cache_hit_ratio"] == 0


def test_load_results(tmp_path):
    path = write(tmp_path / "r.jsonl", sample())
    path.write_text(path.read_text() + "\n")
    assert len(load_results([path])) == 24 and load_results([path], run_id="nope") == []
    (tmp_path / "bad.jsonl").write_text('{"case": "a"}\n')
    with pytest.raises(ResultsError, match="bad.jsonl:1"):
        load_results([tmp_path / "bad.jsonl"])
    (tmp_path / "junk.jsonl").write_text("not json\n")
    with pytest.raises(ResultsError, match="junk.jsonl:1: not a JSON line"):
        load_results([tmp_path / "junk.jsonl"])
    with pytest.raises(ResultsError, match="cannot read"):
        load_results([tmp_path / "missing.jsonl"])


def test_markdown():
    text = render_markdown(build_report(sample()))
    assert "| baseline | 12 | 50% | 50% | 0% | $1.00 | 60s | 1.0 | 70% | $2.00 |" in text
    assert "| harness | 12 | 2 | +50 pts (" in text and "| +$1.00 (+$1.00 to +$1.00) | +30s" in text
    assert "### a" in text and "## Warnings" not in text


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
