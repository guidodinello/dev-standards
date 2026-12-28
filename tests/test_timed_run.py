"""timed_run: real processes and short limits. No gh, no network."""

import ast
import os
import signal
import subprocess
import sys
import time

import pytest
from conftest import REPO_ROOT

import timed_run

LIMIT = 1  # seconds: long enough for a shell to start its child


@pytest.fixture(autouse=True)
def _short_grace(monkeypatch):
    monkeypatch.setattr(timed_run, "STOP_GRACE", 0.5)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _dies(pid: int) -> bool:
    """Whether `pid` goes away: an orphan stays a zombie until init reaps it."""
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not _alive(pid)


def test_returns_the_output_and_exit_code():
    proc = timed_run.run(["sh", "-c", "cat; echo oops >&2; exit 3"], input="hi", timeout=30)
    assert (proc.returncode, proc.stdout, proc.stderr) == (3, "hi", "oops\n")


def test_check_raises_with_the_commands_stderr():
    with pytest.raises(subprocess.CalledProcessError) as e:
        timed_run.run(["sh", "-c", "echo oops >&2; exit 3"], timeout=30, check=True)
    assert e.value.stderr == "oops\n"


@pytest.mark.parametrize(
    "child",
    [
        pytest.param("sleep 60 & echo $! > pid; wait", id="shares-the-pipes"),
        pytest.param("(trap '' TERM; exec sleep 60) & echo $! > pid; wait", id="ignores-sigterm"),
        pytest.param(
            "(trap '' TERM; exec sleep 60) > /dev/null 2>&1 & echo $! > pid; wait",
            id="ignores-sigterm-and-outlives-its-parent",
        ),
    ],
)
def test_a_timeout_ends_the_command_and_what_it_started(tmp_path, child):
    """`gh repo clone` starts git, which must not live on in a dir being deleted."""
    with pytest.raises(timed_run.CommandTimeout):
        timed_run.run(["sh", "-c", child], cwd=tmp_path, timeout=LIMIT)
    assert _dies(int((tmp_path / "pid").read_text()))


def test_a_timeout_returns_even_if_a_process_that_left_the_group_holds_the_pipes(tmp_path):
    script = (
        "import pathlib, subprocess, time\n"
        "child = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
        "pathlib.Path('pid').write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(timed_run.CommandTimeout):
        timed_run.run([sys.executable, "-c", script], cwd=tmp_path, timeout=LIMIT)
    pid = int((tmp_path / "pid").read_text())
    assert _alive(pid)  # it still holds them: the call didn't just wait it out
    os.kill(pid, signal.SIGKILL)


def test_an_interrupt_ends_the_command_and_what_it_started(tmp_path):
    """Ctrl-C reaches only this process: the command is in a session of its own."""
    child = "sleep 60 & echo $! > pid; kill -INT $PPID; wait"
    # A shell starts background jobs with SIGINT ignored, and Python then keeps it so.
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            timed_run.run(["sh", "-c", child], cwd=tmp_path, timeout=30)
    finally:
        signal.signal(signal.SIGINT, before)
    assert _dies(int((tmp_path / "pid").read_text()))


def test_a_timeout_says_which_command_and_what_it_had_written_to_stderr():
    with pytest.raises(timed_run.CommandTimeout) as e:
        timed_run.run(["sh", "-c", "echo waiting for host >&2; sleep 60"], timeout=LIMIT)
    assert str(e.value) == (
        "`sh -c 'echo waiting for host >&2; sleep 60'` timed out after 1s: waiting for host"
    )


def test_a_timed_out_write_has_an_unknown_outcome_and_a_read_does_not():
    assert timed_run.timeout_message("GET", "user") == "GET user timed out after 60s"
    write = timed_run.timeout_message("PATCH", "repos/o/r")
    assert "the outcome is unknown: it may or may not have been applied" in write


@pytest.mark.parametrize("script", ["timed_run.py", "github-standard.py"])
def test_scripts_the_system_python_runs_keep_to_3_10_syntax(script):
    """ruff formats for 3.14, where `except (A, B):` loses its parentheses: a syntax
    error for the system python3 that runs github-standard.py."""
    ast.parse((REPO_ROOT / script).read_text(), feature_version=(3, 10))
