import sys
from pathlib import Path

import pytest

from ccorch.bench import BenchError, check_case, load_bench, load_case, materialize
from ccorch.cli import main
from ccorch.proc import SubprocessRunner

from conftest import git

CHECK = [sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"]
PLAN = '''goal = "a calculator"

[[tasks]]
id = "add"
title = "Implement add"
prompt = "Make calc.add return the sum."
'''
HIDDEN_TEST = '''import unittest
from calc import add

class T(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
'''


def make_case(root: Path, name="calc", *, start="def add(a, b):\n    return 0\n",
              solution="def add(a, b):\n    return a + b\n", check=CHECK, extra="", plan=PLAN):
    case = root / name
    (case / "repo").mkdir(parents=True)
    (case / "hidden").mkdir()
    (case / "repo" / "calc.py").write_text(start)
    (case / "hidden" / "test_calc.py").write_text(HIDDEN_TEST)
    if solution is not None:
        (case / "solution").mkdir()
        (case / "solution" / "calc.py").write_text(solution)
    if plan is not None:
        (case / "plan.toml").write_text(plan)
    lines = [f'description = "test case"', f"check = {list(check)!r}".replace("'", '"')]
    (case / "case.toml").write_text("\n".join(lines) + "\n" + extra)
    return case


def test_a_fair_case_is_ok(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    assert case.id == "calc" and case.plan.goal == "a calculator" and case.timeout_seconds == 600
    report = check_case(case, tmp_path / "work", SubprocessRunner())
    assert report.ok and not report.warnings and report.status == "ok"
    assert report.notes[0].startswith("at the start the hidden check failed (exit 1): ")


def test_a_case_already_solved_at_the_start_is_flagged(tmp_path):
    case = load_case(make_case(tmp_path / "bench", start="def add(a, b):\n    return a + b\n"))
    report = check_case(case, tmp_path / "work", SubprocessRunner())
    assert not report.ok and "already passes" in report.problems[0]


def test_a_wrong_solution_is_flagged(tmp_path):
    case = load_case(make_case(tmp_path / "bench", solution="def add(a, b):\n    return a - b\n"))
    report = check_case(case, tmp_path / "work", SubprocessRunner())
    assert not report.ok and "with the solution applied" in report.problems[0]


def test_no_solution_is_only_a_warning(tmp_path):
    case = load_case(make_case(tmp_path / "bench", solution=None))
    report = check_case(case, tmp_path / "work", SubprocessRunner())
    assert report.ok and "no solution/" in report.warnings[0]
    assert report.status == "unverified" and not report.verified


def test_visible_check_must_pass_with_the_solution(tmp_path):
    fail = [sys.executable, "-c", "raise SystemExit(3)"]
    extra = f"visible_check = {fail!r}\n".replace("'", '"')
    case = load_case(make_case(tmp_path / "bench", extra=extra))
    assert case.visible_check == tuple(fail)
    report = check_case(case, tmp_path / "work", SubprocessRunner())
    assert report.problems == ["the visible check failed (exit 3) with the solution applied: (no output)"]


def test_a_check_that_times_out_is_flagged(tmp_path):
    slow = [sys.executable, "-c", "import time; time.sleep(5)"]
    case = load_case(make_case(tmp_path / "bench", check=slow, extra="timeout_seconds = 1\n"))
    report = check_case(case, tmp_path / "work", SubprocessRunner())
    assert any("timed out at the start" in p for p in report.problems)


def test_a_check_that_cannot_start_is_flagged(tmp_path):
    case = load_case(make_case(tmp_path / "bench", check=["no-such-command-xyz"]))
    report = check_case(case, tmp_path / "work", SubprocessRunner())
    assert any("could not start" in p for p in report.problems)


@pytest.mark.parametrize("change, message", [
    (lambda c: (c / "case.toml").write_text('description = "x"\n'), "`check` is required"),
    (lambda c: (c / "case.toml").write_text('check = []\n'), "non-empty list"),
    (lambda c: (c / "case.toml").write_text('check = ["x"]\nfoo = 1\n'), "unknown key(s): foo"),
    (lambda c: (c / "case.toml").write_text('id = "Bad Id"\ncheck = ["x"]\n'), "id must be"),
    (lambda c: (c / "case.toml").write_text('check = ["x"]\ntimeout_seconds = 0\n'), "timeout_seconds"),
    (lambda c: (c / "case.toml").write_text('check = ['), "case.toml"),
    (lambda c: (c / "plan.toml").unlink(), "exactly one of plan.toml or plan.json"),
    (lambda c: (c / "plan.json").write_text("{}"), "exactly one of plan.toml or plan.json"),
    (lambda c: (c / "plan.toml").write_text("tasks = 3\n"), "plan"),
    (lambda c: __import__("shutil").rmtree(c / "hidden"), "missing the hidden/"),
    (lambda c: (c / "hidden" / "test_calc.py").unlink(), "hidden/ has no files"),
    (lambda c: ((c / "hidden" / "test_calc.py").unlink(), (c / "hidden" / "sub").mkdir()), "hidden/ has no files"),
    (lambda c: (c / "repo" / "link.py").symlink_to("/etc/hostname"), "symlinks are not allowed"),
    (lambda c: (c / "repo" / "tests").symlink_to(c / "hidden"), "symlinks are not allowed"),
    (lambda c: (c / "solution" / "x.py").symlink_to("calc.py"), "symlinks are not allowed"),
    (lambda c: (c / "repo" / ".git").mkdir(), "git metadata"),
    (lambda c: (c / "hidden" / "pkg" / ".git").mkdir(parents=True), "git metadata"),
])
def test_malformed_cases_are_rejected(tmp_path, change, message):
    case = make_case(tmp_path)
    change(case)
    with pytest.raises(BenchError, match=__import__("re").escape(message)):
        load_case(case)


def test_load_bench_finds_cases_in_order_and_rejects_duplicate_ids(tmp_path):
    make_case(tmp_path / "bench", "b-case")
    make_case(tmp_path / "bench", "a-case")
    (tmp_path / "bench" / "notes").mkdir()
    assert [c.id for c in load_bench(tmp_path / "bench")] == ["a-case", "b-case"]
    assert [c.id for c in load_bench(tmp_path / "bench" / "a-case")] == ["a-case"]
    (tmp_path / "bench" / "b-case" / "case.toml").write_text('id = "a-case"\ncheck = ["x"]\n')
    with pytest.raises(BenchError, match="share the id"):
        load_bench(tmp_path / "bench")
    with pytest.raises(BenchError, match="no case directories"):
        load_bench(tmp_path / "bench" / "notes")


def test_materialize_commits_only_the_starting_files(tmp_path):
    case = load_case(make_case(tmp_path / "bench"))
    dest = tmp_path / "trial"
    commit = materialize(case, dest, SubprocessRunner())
    assert git(dest, "rev-parse", "HEAD").strip() == commit
    assert git(dest, "ls-files").split() == ["calc.py"]
    assert git(dest, "branch", "--show-current").strip() == "main"
    with pytest.raises(BenchError, match="not empty"):
        materialize(case, dest, SubprocessRunner())


def test_cli_eval_check(tmp_path, capsys):
    make_case(tmp_path / "bench", "good")
    assert main(["eval", "check", str(tmp_path / "bench")]) == 0
    assert "good: ok" in capsys.readouterr().out
    make_case(tmp_path / "bench", "solved", start="def add(a, b):\n    return a + b\n")
    make_case(tmp_path / "bench", "unsolved", solution=None)
    assert main(["eval", "check", str(tmp_path / "bench"), "--keep", str(tmp_path / "keep")]) == 1
    out = capsys.readouterr().out
    assert "solved: NOT OK" in out and "unsolved: unverified" in out
    assert "1 ok, 1 unverified (no solution), 1 not ok" in out
    assert (tmp_path / "keep" / "good" / "solved" / "test_calc.py").exists()
    assert main(["eval", "check", str(tmp_path / "bench"), "--keep", str(tmp_path / "keep")]) == 2
    assert main(["eval", "check", str(tmp_path / "missing")]) == 2
    (tmp_path / "file").write_text("x")
    assert main(["eval", "check", str(tmp_path / "bench"), "--keep", str(tmp_path / "file")]) == 2


def test_ignored_files_are_part_of_the_start(tmp_path):
    case_dir = make_case(tmp_path / "bench")
    (case_dir / "repo" / ".gitignore").write_text("data.txt\n")
    (case_dir / "repo" / "data.txt").write_text("fixture")
    dest = tmp_path / "trial"
    materialize(load_case(case_dir), dest, SubprocessRunner())
    assert sorted(git(dest, "ls-files").split()) == [".gitignore", "calc.py", "data.txt"]
    assert git(dest, "status", "--porcelain", "--ignored") == ""


def test_an_empty_repo_gives_an_empty_start_commit(tmp_path):
    case_dir = make_case(tmp_path / "bench")
    (case_dir / "repo" / "calc.py").unlink()
    dest = tmp_path / "trial"
    commit = materialize(load_case(case_dir), dest, SubprocessRunner())
    assert len(commit) == 40 and git(dest, "ls-files") == ""


def test_the_id_comes_from_the_folder_even_for_dot(tmp_path, monkeypatch):
    case_dir = make_case(tmp_path / "bench", "my-case")
    monkeypatch.chdir(case_dir)
    assert load_case(".").id == "my-case"
    bad = make_case(tmp_path / "bench", "Bad_Name")
    with pytest.raises(BenchError, match="set `id` in case.toml"):
        load_case(bad)


def test_a_visible_check_that_cannot_start_is_flagged(tmp_path):
    extra = 'visible_check = ["no-such-command-xyz"]\n'
    report = check_case(load_case(make_case(tmp_path / "bench", extra=extra)), tmp_path / "w", SubprocessRunner())
    assert any(p.startswith("the visible check could not start") for p in report.problems)


def test_python_bytecode_is_ignored_in_the_trial_repo(tmp_path):
    dest = tmp_path / "trial"
    materialize(load_case(make_case(tmp_path / "bench")), dest, SubprocessRunner())
    (dest / "__pycache__").mkdir()
    (dest / "__pycache__" / "calc.cpython-314.pyc").write_bytes(b"\0")
    (dest / "calc.pyc").write_bytes(b"\0")
    assert git(dest, "status", "--porcelain", "--untracked-files=all") == ""
