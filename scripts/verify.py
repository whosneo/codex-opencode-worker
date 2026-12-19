"""Run a caller-provided verification argv after the model completes."""

import math
import subprocess
import time
from pathlib import Path

import lifecycle

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
MAX_ARGS = 64
MAX_ARG_LENGTH = 4096


def command(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ARGS:
        raise ValueError("verify must be a non-empty argv array")
    if not all(
        isinstance(arg, str) and len(arg) <= MAX_ARG_LENGTH and "\0" not in arg
        for arg in value
    ):
        raise ValueError("verify argv must contain strings")
    if not value[0].strip():
        raise ValueError("verify command requires an executable")
    return list(value)


def timeout(value):
    if value is None:
        return DEFAULT_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("verify_timeout must be a positive number")
    if not math.isfinite(value) or value <= 0 or value > MAX_TIMEOUT:
        raise ValueError("verify_timeout must be a positive number up to 600")
    return float(value)


def run(command, cwd, folder, timeout=DEFAULT_TIMEOUT):
    """Run argv without a shell, discarding potentially sensitive logs."""
    folder = Path(folder)
    cancel = folder / "cancel"
    evidence = {
        "status": "failed",
        "exit": None,
        "duration_ms": 0,
    }
    start = time.monotonic()
    if cancel.exists():
        evidence["status"] = "cancelled"
        return evidence
    try:
        proc = subprocess.Popen(
            list(command),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except (OSError, ValueError):
        evidence["error"] = "Verification command failed to start"
        evidence["duration_ms"] = int((time.monotonic() - start) * 1000)
        return evidence

    rc = lifecycle.wait_for_child(proc, cancel, timeout)
    evidence["duration_ms"] = int((time.monotonic() - start) * 1000)
    if isinstance(rc, str):
        evidence["status"] = rc
    else:
        evidence["exit"] = rc
        evidence["status"] = "passed" if rc == 0 else "failed"
    return evidence
