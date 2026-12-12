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


def test_visible_checks_pass_for_each_parallel_task_alone(tmp_path):
    """The harness runs the visible check in each task's worktree, where only that task's part
    is done; a check that needs the other tasks' work would push workers out of their scope."""
    import shutil
    import subprocess

    case = next(c for c in load_bench(BENCH) if c.id == "textutils")
    for module in ("slugify", "wrap", "roman"):
        work = tmp_path / module
        shutil.copytree(case.path / "repo", work)
        shutil.copy(case.path / "solution" / f"{module}.py", work)
        done = subprocess.run(list(case.visible_check), cwd=work, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, (module, done.stderr)
