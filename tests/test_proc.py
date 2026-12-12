import sys

import pytest

from ccorch.proc import CommandError, SubprocessRunner, TIMEOUT_RETURNCODE


def test_captures_output_and_exit_code(tmp_path):
    runner = SubprocessRunner()
    result = runner.run([sys.executable, "-c", "import sys; print('hi'); sys.exit(3)"], cwd=tmp_path)
    assert result.returncode == 3
    assert result.stdout.strip() == "hi"
    with pytest.raises(CommandError, match="command failed"):
        result.check()


def test_passes_stdin():
    result = SubprocessRunner().run([sys.executable, "-c", "print(input().upper())"], input="abc\n")
    assert result.check().stdout.strip() == "ABC"


def test_timeout_becomes_result():
    result = SubprocessRunner().run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.2)
    assert result.returncode == TIMEOUT_RETURNCODE
    assert "timed out" in result.stderr


def test_missing_binary_becomes_result():
    result = SubprocessRunner().run(["definitely-not-a-real-binary-xyz"])
    assert result.returncode == 127
