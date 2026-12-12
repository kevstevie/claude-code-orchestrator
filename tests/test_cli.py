import pytest

from ccorch import __version__
from ccorch.cli import main


def test_init_writes_config_and_refuses_overwrite(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    assert (tmp_path / "orchestrator.toml").exists()
    assert main(["init"]) == 1
    assert main(["init", "--force"]) == 0


def test_check_config_reports_errors(tmp_path, capsys):
    bad = tmp_path / "c.toml"
    bad.write_text("max_parallel = 0\n")
    assert main(["-c", str(bad), "check-config"]) == 2
    assert "max_parallel" in capsys.readouterr().err


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_init_creates_parent_directories_and_check_config_succeeds(tmp_path, capsys):
    path = tmp_path / "conf" / "nested" / "orch.toml"
    assert main(["-c", str(path), "init"]) == 0
    assert main(["-c", str(path), "check-config"]) == 0
    assert "max_parallel=2" in capsys.readouterr().out


def test_show_prints_execution_order(tmp_path, capsys):
    plan = tmp_path / "plan.toml"
    plan.write_text(
        'goal = "g"\n[[tasks]]\nid = "b"\ntitle = "B"\nprompt = "p"\ndepends_on = ["a"]\n'
        '[[tasks]]\nid = "a"\ntitle = "A"\nprompt = "p"\n'
    )
    assert main(["show", str(plan)]) == 0
    out = capsys.readouterr().out
    assert out.index("a: A") < out.index("b: B")
    assert "(after: a)" in out


def test_show_reports_plan_errors(tmp_path, capsys):
    plan = tmp_path / "plan.toml"
    plan.write_text('goal = "g"\ntasks = []\n')
    assert main(["show", str(plan)]) == 2
    assert "plan error" in capsys.readouterr().err


def test_example_plan_is_valid(capsys):
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "examples" / "plan.toml"
    assert main(["show", str(example)]) == 0


def _write_plan(path):
    path.write_text(
        'goal = "g"\n[[tasks]]\nid = "a"\ntitle = "A"\nprompt = "p"\n'
        '[[tasks]]\nid = "b"\ntitle = "B"\nprompt = "p"\ndepends_on = ["a"]\n'
    )
    return path


def test_run_dry_run(tmp_path, capsys):
    plan = _write_plan(tmp_path / "plan.toml")
    assert main(["run", str(plan), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would run 2 task(s)" in out and "- b: B" in out


def test_run_and_status_with_fake_claude(repo, monkeypatch, capsys):
    import sys
    from pathlib import Path

    fake = Path(repo.parent / "fake_claude.py")
    fake.write_text(
        "import json, sys, pathlib\n"
        "prompt = sys.stdin.read()\n"
        "tid = [l.split(': ',1)[1] for l in prompt.splitlines() if l.startswith('Task ID: ')][0]\n"
        "pathlib.Path(tid + '.txt').write_text(tid)\n"
        "print(json.dumps({'type':'result','is_error':False,'result':'done '+tid,"
        "'session_id':'s','total_cost_usd':0.5,'num_turns':1}))\n"
    )
    config = repo.parent / "orchestrator.toml"
    config.write_text(f'[agent]\ncommand = ["{sys.executable}", "{fake}"]\n[review]\nenabled = false\n')
    plan = _write_plan(repo.parent / "plan.toml")
    monkeypatch.chdir(repo)
    assert main(["-c", str(config), "run", str(plan)]) == 0
    assert "succeeded: 2" in capsys.readouterr().out
    assert main(["-c", str(config), "status"]) == 0
    out = capsys.readouterr().out
    assert "a" in out and "succeeded" in out and "$  0.50" in out
    assert "run logs:" in out
    worker_log = repo / ".ccorch" / "logs" / "a" / "001-worker.json"
    assert worker_log.exists() and "Task ID: a" in worker_log.read_text()
    assert main(["-c", str(config), "reset", "a"]) == 0
    assert "a: pending" in capsys.readouterr().out
    assert main(["-c", str(config), "reset", "nope"]) == 2


def test_dry_run_rejects_unknown_ids(tmp_path, capsys):
    plan = _write_plan(tmp_path / "plan.toml")
    assert main(["run", str(plan), "--dry-run", "--only", "zzz"]) == 2
    assert "unknown task id" in capsys.readouterr().err


def test_status_with_corrupt_state(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    (repo / ".ccorch").mkdir()
    (repo / ".ccorch" / "state.json").write_text("{oops")
    assert main(["status"]) == 2
    assert "corrupt" in capsys.readouterr().err


def test_status_without_runs(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    assert main(["status"]) == 0
    assert "no runs yet" in capsys.readouterr().out


def test_run_outside_git_repo(tmp_path, monkeypatch, capsys):
    plan = _write_plan(tmp_path / "plan.toml")
    monkeypatch.chdir(tmp_path)
    assert main(["run", str(plan)]) == 2
    assert "git repository" in capsys.readouterr().err
