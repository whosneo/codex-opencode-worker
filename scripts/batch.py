"""Concurrent isolated batch dispatch for delegate task arguments."""

import os
from concurrent.futures import ThreadPoolExecutor


def _prepare(raw):
    if not isinstance(raw, dict):
        raise ValueError("Each task must be a dict")
    if "session" in raw or "retry" in raw:
        raise ValueError("Batch tasks do not allow session or retry")
    cwd = raw.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise ValueError("cwd must be an absolute path")
    task = raw.get("task")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a non-empty string")
    item = dict(raw)
    item["isolate"] = True
    return item


def _submit_one(submit, item):
    try:
        return submit(item)
    except Exception as exc:  # noqa: BLE001 - isolate per-task submission errors
        return {"error": str(exc) or type(exc).__name__}


def dispatch(tasks, submit):
    """Validate 1..4 tasks and submit them concurrently, preserving order."""
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 4:
        raise ValueError("tasks must be a list of 1 to 4 dicts")
    if not callable(submit):
        raise TypeError("submit must be callable")
    items = [_prepare(task) for task in tasks]
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        futures = [pool.submit(_submit_one, submit, item) for item in items]
        return [future.result() for future in futures]
