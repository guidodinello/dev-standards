"""timed_run — run a `gh` or `git` command with a time limit that really ends it.

`subprocess.run(timeout=)` kills only the process it started. `gh repo clone` starts
`git`, which would live on and keep writing into a temp dir the caller is deleting.
Here each command gets its own session, so on a timeout (or Ctrl-C) the whole process
group is stopped.

The cost: a command in its own session has no terminal, so git and ssh can't ask for a
passphrase or a host key. They fail at once instead, with the reason on stderr. Agents
(ssh-agent, 1Password, a keychain) still work.

Standard library only, and no syntax newer than Python 3.10: github-standard.py runs
under the system python3, not this project's environment.
"""

import contextlib
import os
import shlex
import signal
import subprocess
from pathlib import Path

# Limits in seconds, by kind of call. Read when a call is made, never bound as a
# default argument, so a test can shorten them.
API_TIMEOUT = 60  # one `gh api` call: GitHub itself ends a request after 10 s
GIT_TIMEOUT = 60  # git on a local repo, and `git ls-remote`
CLONE_TIMEOUT = 300  # a clone, or a git command that downloads files in a blobless one

# How long a command gets to exit after SIGTERM (git removes its lock files), and how
# long to wait for its output to close after SIGKILL.
STOP_GRACE = 5


class CommandTimeout(subprocess.TimeoutExpired):
    """A TimeoutExpired whose text says which command, and what it had written to
    stderr by then: often the only hint of what it was waiting for."""

    def __str__(self) -> str:
        text = f"`{shlex.join(self.cmd)}` timed out after {self.timeout}s"
        return f"{text}: {self.stderr.strip()}" if self.stderr.strip() else text


def _signal_group(proc: subprocess.Popen[str], sig: signal.Signals) -> None:
    # The group is gone already, or (macOS) has only zombies left.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def _stop(proc: subprocess.Popen[str]) -> str:
    """End the command and everything it started; returns its stderr so far. Bounded:
    a process that left the group can still hold the pipes open."""
    try:
        _signal_group(proc, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            return proc.communicate(timeout=STOP_GRACE)[1]
    finally:
        # Even when the command itself has exited: a child may have ignored SIGTERM.
        _signal_group(proc, signal.SIGKILL)
    try:
        return proc.communicate(timeout=STOP_GRACE)[1]
    except subprocess.TimeoutExpired as e:
        return (e.stderr or b"").decode(errors="replace")


def run(
    cmd: list[str],
    *,
    timeout: float,
    input: str | None = None,
    cwd: Path | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """`subprocess.run` with captured text output and a limit that stops the command's
    children too. Raises CommandTimeout, and CalledProcessError with `check`."""
    with subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise CommandTimeout(cmd, timeout, stderr=_stop(proc)) from None
        except BaseException:  # Ctrl-C reaches only this process, not the new session
            _stop(proc)
            raise
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, stdout, stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def timeout_message(method: str, path: str) -> str:
    """What to report for a `gh api` call that timed out. A read changed nothing. A
    write may have reached GitHub before the limit, so it is neither done nor not done."""
    text = f"{method} {path} timed out after {API_TIMEOUT}s"
    if method == "GET":
        return text
    return f"{text}; the outcome is unknown: it may or may not have been applied. Re-run to check"
