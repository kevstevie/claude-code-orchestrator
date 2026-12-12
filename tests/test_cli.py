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
