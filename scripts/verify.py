"""Run a caller-provided verification argv after the model completes."""

import math
import os
import subprocess
import threading
import time
from pathlib import Path

import lifecycle

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 600
MAX_ARGS = 64
MAX_ARG_LENGTH = 4096
MAX_CAPTURE = 16384


class Evidence(dict):
    """JSON-safe evidence; captured output stays in memory only."""

    output = ""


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


def _capture(stream, sink):
    try:
        fd = stream.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            sink.extend(chunk)
            if len(sink) > MAX_CAPTURE:
                del sink[: len(sink) - MAX_CAPTURE]
    except (OSError, ValueError):
        pass


def run(command, cwd, folder, timeout=DEFAULT_TIMEOUT, *, capture=False):
    """Run argv without a shell, keeping only transient bounded output."""
    folder = Path(folder)
    cancel = folder / "cancel"
    evidence = Evidence(status="failed", exit=None, duration_ms=0)
    start = time.monotonic()
    if cancel.exists():
        evidence["status"] = "cancelled"
        return evidence
    try:
        proc = subprocess.Popen(
            list(command),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except (OSError, ValueError):
        evidence["error"] = "Verification command failed to start"
        evidence["duration_ms"] = int((time.monotonic() - start) * 1000)
        return evidence

    captured = bytearray()
    if not capture:
        rc = lifecycle.wait_for_child(proc, cancel, timeout)
    else:
        reader = threading.Thread(
            target=_capture, args=(proc.stdout, captured), daemon=True
        )
        reader.start()
        try:
            rc = lifecycle.wait_for_child(proc, cancel, timeout)
        finally:
            reader.join(timeout=1.0)
            try:
                proc.stdout.close()
            except OSError:
                pass
    evidence["duration_ms"] = int((time.monotonic() - start) * 1000)
    if isinstance(rc, str):
        evidence["status"] = rc
    else:
        evidence["exit"] = rc
        evidence["status"] = "passed" if rc == 0 else "failed"
    if (
        evidence["status"] == "failed"
        and isinstance(evidence["exit"], int)
        and not isinstance(evidence["exit"], bool)
    ):
        evidence.output = bytes(captured).decode("utf-8", "replace")
    return evidence
