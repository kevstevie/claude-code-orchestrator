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
    try:
        main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    assert __version__ in capsys.readouterr().out
