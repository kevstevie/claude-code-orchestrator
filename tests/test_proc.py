import os
import sys
import time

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


def test_timeout_kills_the_whole_process_group(tmp_path):
    marker = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(marker)!r}, 'w').write(str(p.pid)); time.sleep(30)"
    )
    result = SubprocessRunner().run([sys.executable, "-c", script], timeout=1)
    assert result.returncode == TIMEOUT_RETURNCODE
    child = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("grandchild process survived the timeout")


def test_non_executable_file_becomes_result(tmp_path):
    script = tmp_path / "script.sh"
    script.write_text("echo hi\n")
    result = SubprocessRunner().run([str(script)])
    assert result.returncode == 126 and result.stderr


def test_missing_cwd_is_not_reported_as_missing_command(tmp_path):
    result = SubprocessRunner().run([sys.executable, "-c", "pass"], cwd=tmp_path / "nope")
    assert result.returncode == 126
    assert "working directory does not exist" in result.stderr
