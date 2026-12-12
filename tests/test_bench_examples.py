"""The example benchmark in bench/ must stay loadable; CI also runs `ccorch eval check bench/`."""

from pathlib import Path

from ccorch.bench import load_bench
from ccorch.evaluate import baseline_prompt

BENCH = Path(__file__).resolve().parent.parent / "bench"


def test_example_cases_load():
    cases = load_bench(BENCH)
    assert [c.id for c in cases] == ["durations", "inventory", "textutils"]
    for case in cases:
        assert case.visible_check and case.solution_dir is not None
        assert all(task.acceptance for task in case.plan.tasks)
        assert "test_hidden" not in baseline_prompt(case)
    inventory = next(c for c in cases if c.id == "inventory")
    assert [t.id for t in inventory.plan.topological_order()] == ["add-stock", "remove-stock", "report"]
