"""Model selection and local usage aggregation."""

import json
import math
import os
import re
from datetime import date, datetime
from pathlib import Path

MODELS = ("flash", "pro")


def route(task, model="auto"):
    """Return flash or pro. Auto always uses Flash; explicit models win."""
    if model == "flash" or model == "pro":
        return model
    if model != "auto":
        raise ValueError("model must be auto, flash, or pro")
    if not isinstance(task, str):
        raise TypeError("task must be a string")
    return "flash"


def _read_json(path):
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeError, ValueError):
        return None


def _is_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not isinstance(value, float) or math.isfinite(value)


def _validate_day(day):
    if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("day must be YYYY-MM-DD")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise ValueError("day must be YYYY-MM-DD")
    return day


def _empty_totals():
    return {"jobs": 0, "statuses": {}, "tokens": {}}


def usage(root, day=None, cwd=None):
    """Aggregate valid local meta/result job files without exposing content."""
    if day is not None:
        day = _validate_day(day)
    cwd_filter = None
    if cwd is not None:
        if not isinstance(cwd, (str, os.PathLike)):
            raise ValueError("cwd must be an absolute path")
        value = os.fspath(cwd)
        if not isinstance(value, str) or not os.path.isabs(value):
            raise ValueError("cwd must be an absolute path")
        cwd_filter = os.path.realpath(value)

    totals = {model: _empty_totals() for model in MODELS}
    root = Path(root)
    if not root.is_dir():
        return totals

    for job in root.iterdir():
        if not job.is_dir():
            continue
        meta = _read_json(job / "meta")
        result = _read_json(job / "result")
        if not isinstance(meta, dict) or not isinstance(result, dict):
            continue

        job_cwd = meta.get("cwd")
        model = meta.get("model")
        started = meta.get("started")
        if (
            not isinstance(job_cwd, str)
            or not os.path.isabs(job_cwd)
            or model not in MODELS
            or not _is_number(started)
        ):
            continue

        status = result.get("status")
        tokens = result.get("tokens")
        if (
            not isinstance(status, str)
            or not status.strip()
            or not isinstance(tokens, dict)
        ):
            continue

        if day is not None:
            try:
                actual_day = datetime.fromtimestamp(started).strftime("%Y-%m-%d")
            except (OSError, OverflowError, ValueError):
                continue
            if actual_day != day:
                continue
        if cwd_filter is not None and os.path.realpath(job_cwd) != cwd_filter:
            continue

        entry = totals[model]
        entry["jobs"] += 1
        entry["statuses"][status] = entry["statuses"].get(status, 0) + 1
        for category, value in tokens.items():
            if _is_number(value):
                entry["tokens"][category] = entry["tokens"].get(category, 0) + value

    return totals
