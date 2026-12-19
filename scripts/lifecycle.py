"""Run a child process with a cancel marker and bounded timeout."""

import os
import signal
import subprocess
import time
from pathlib import Path

INTERRUPTED_AFTER = 1850
POLL = 0.25
GRACE = 2.0


def _signal_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


def _stop(proc):
    _signal_group(proc.pid, signal.SIGINT)
    # Keep the leader unreaped until the final signal so its PID cannot be reused.
    time.sleep(GRACE)
    try:
        _signal_group(proc.pid, signal.SIGKILL)
    except PermissionError:
        # Darwin may report EPERM for a group containing only a zombie.
        if proc.poll() is None:
            raise
    proc.wait()


def execute(args, folder, timeout=1800):
    """Return child exit code, "cancelled", or "timeout"."""
    folder = Path(folder)
    cancel = folder / "cancel"
    with (folder / "events").open("wb") as events:
        if cancel.exists():
            return "cancelled"
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=events,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return wait_for_child(proc, cancel, timeout)


def wait_for_child(proc, cancel, timeout):
    deadline = time.monotonic() + timeout
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                return rc
            if cancel.exists():
                _stop(proc)
                return "cancelled"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _stop(proc)
                return "timeout"
            time.sleep(min(POLL, remaining))
    except BaseException:
        _stop(proc)
        raise
