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
