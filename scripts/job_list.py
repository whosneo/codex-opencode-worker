"""Compact read-only report of local worker jobs."""

import json
import math
import os
import re
import stat
import time
from datetime import datetime
from pathlib import Path

import policy
from lifecycle import INTERRUPTED_AFTER

_JOB = re.compile(r"[0-9a-f]{32}")
_TOKEN_KEYS = ("input", "output", "reasoning", "cache_read", "cache_write")
_KEYS = {
    "cwd", "day", "status", "pending", "archive_failed", "limit", "offset",
    "_project_ids",
}


def _number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _count(value):
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _json(path):
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _duration(started, end):
    try:
        delta = end - started
    except TypeError:
        return 0
    if not math.isfinite(delta) or delta <= 0:
        return 0
    return int(round(delta * 1000))


def _tokens(raw):
    if not isinstance(raw, dict):
        return None
    out = {}
    for key in _TOKEN_KEYS:
        value = raw.get(key)
        if _number(value):
            out[key] = value
    return out or None


def _verification(raw, status):
    if not isinstance(raw, dict):
        return None, None
    value = raw.get("status")
    if value not in ("passed", "failed", "skipped", "timeout", "cancelled"):
        value = "failed"
    compact = {"status": value}
    exit_code = raw.get("exit")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        compact["exit"] = exit_code
    duration = raw.get("duration_ms")
    if _number(duration) and duration >= 0:
        compact["duration_ms"] = (
            duration if isinstance(duration, int) else int(round(duration))
        )
    return compact, status == "completed" and value == "passed"


def _archive_failed(result):
    archive = result.get("archive")
    return (
        isinstance(archive, dict)
        and archive.get("status") in ("error", "failed")
    )


def _retained(value):
    if not isinstance(value, str) or not os.path.isabs(value):
        return False
    try:
        return stat.S_ISDIR(os.lstat(value).st_mode)
    except (OSError, ValueError):
        return False


def _successor(folder):
    marker = folder / "successor"
    try:
        if marker.is_symlink() or not marker.is_file():
            return False, None
        raw = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False, None
    return True, raw if _JOB.fullmatch(raw) else None


def _validate(args):
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    extra = set(args) - _KEYS
    if extra:
        raise ValueError("Unsupported job list arguments")
    cwd = args.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, (str, os.PathLike)):
            raise ValueError("cwd must be an absolute path")
        cwd = os.fspath(cwd)
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise ValueError("cwd must be an absolute path")
        cwd = os.path.realpath(cwd)
    day = args.get("day")
    if day is not None:
        day = policy._validate_day(day)
    status = args.get("status")
    if status is not None and (
        not isinstance(status, str) or not status.strip()
    ):
        raise ValueError("status must be a non-empty string")
    for name in ("pending", "archive_failed"):
        value = args.get(name)
        if value is not None and not isinstance(value, bool):
            raise ValueError(name + " must be boolean")
    limit = args.get("limit", 20)
    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not 1 <= limit <= 100
    ):
        raise ValueError("limit must be an integer from 1 to 100")
    offset = args.get("offset", 0)
    if (
        not isinstance(offset, int)
        or isinstance(offset, bool)
        or offset < 0
    ):
        raise ValueError("offset must be a non-negative integer")
    ids = None
    if "_project_ids" in args:
        raw = args["_project_ids"]
        if not isinstance(raw, list) or any(
            not isinstance(item, str) for item in raw
        ):
            raise ValueError("_project_ids must be a list of IDs")
        ids = set(raw)
    return (
        cwd, day, status, args.get("pending"), args.get("archive_failed"),
        limit, offset, ids,
    )


def _record(folder, meta, cwd, model, started, status, result, retained):
    has_result = result is not None
    if has_result:
        duration = result.get("duration_ms")
        if not _number(duration) or duration < 0:
            try:
                end = (folder / "result").stat().st_mtime
            except OSError:
                return None
            duration = (end - started) * 1000
        duration_ms = max(0, int(round(duration)))
    else:
        try:
            mtime = folder.stat().st_mtime
        except OSError:
            return None
        now = time.time()
        duration_ms = _duration(
            started, mtime if status == "interrupted" else now
        )

    repairs = (
        _count(result.get("repairs")) if has_result else 0
    )
    failures = _count(meta.get("failures"))
    tokens = _tokens(result.get("tokens")) if has_result else None
    raw_verification = result.get("verification") if has_result else None
    verification, verified = _verification(raw_verification, status)
    archive_failed = _archive_failed(result) if has_result else False
    resumed, successor = _successor(folder)
    pending = (
        retained
        and not resumed
        and not meta.get("peer_review")
        and status not in ("running", "cancelling")
    )

    has_worktree = "worktree" in meta
    recover = None
    if not resumed and not meta.get("peer_review") and "integration" not in meta:
        if status in ("failed", "timeout", "interrupted", "cancelled"):
            if has_worktree and retained:
                recover = "resume"
            elif (
                status in ("failed", "timeout", "interrupted")
                and not has_worktree
            ):
                recover = "retry"
    return {
        "id": folder.name,
        "started": started,
        "status": status,
        "cwd": cwd,
        "model": model,
        "duration_ms": duration_ms,
        "repairs": repairs,
        "failures": failures,
        "tokens": tokens,
        "verification": verification,
        "verified": verified,
        "worktree_retained": retained,
        "pending": pending,
        "archive_failed": archive_failed,
        "resumed": resumed,
        "successor": successor,
        "recover": recover,
        **{key: meta[key] for key in ("resume_of", "retry_of")
           if isinstance(meta.get(key), str) and _JOB.fullmatch(meta[key])},
    }


def _empty():
    return {
        "jobs": [],
        "total": 0,
        "totals": {
            "jobs": 0,
            "duration_ms": 0,
            "repairs": 0,
            "failures": 0,
            "tokens": {},
        },
    }


def query(root, args=None):
    """Return a compact, newest-first report of valid local job folders."""
    (
        cwd_filter, day, status_filter, pending_filter, archive_filter,
        limit, offset, ids,
    ) = _validate(args)
    root = Path(root)
    if not root.is_dir():
        return _empty()

    records = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return _empty()
    for folder in entries:
        if not _JOB.fullmatch(folder.name) or folder.is_symlink():
            continue
        try:
            if not folder.is_dir():
                continue
        except OSError:
            continue
        meta = _json(folder / "meta")
        if meta is None:
            continue
        cwd = meta.get("cwd")
        model = meta.get("model")
        started = meta.get("started")
        if (
            not isinstance(cwd, str)
            or "\0" in cwd
            or not os.path.isabs(cwd)
            or model not in policy.MODELS
            or not _number(started)
        ):
            continue
        if ids is None and cwd_filter is not None and os.path.realpath(cwd) != cwd_filter:
            continue
        if ids is not None and folder.name not in ids:
            continue
        try:
            datetime.fromtimestamp(started)
        except (OSError, OverflowError, ValueError):
            continue
        if day is not None:
            if datetime.fromtimestamp(started).strftime("%Y-%m-%d") != day:
                continue

        result_path = folder / "result"
        if os.path.lexists(result_path):
            result = _json(result_path)
            if result is None:
                continue
            status = result.get("status")
            if status not in ("completed", "failed", "timeout", "cancelled", "interrupted",
                              "busy", "running", "cancelling"):
                continue
        else:
            result = None
            try:
                mtime = folder.stat().st_mtime
            except OSError:
                continue
            status = (
                "interrupted"
                if time.time() - mtime > INTERRUPTED_AFTER
                else "running"
            )
        retained = _retained(meta.get("worktree"))
        record = _record(
            folder, meta, cwd, model, started, status, result, retained
        )
        if record is None:
            continue
        if status_filter is not None and record["status"] != status_filter:
            continue
        if pending_filter is not None and record["pending"] != pending_filter:
            continue
        if (
            archive_filter is not None
            and record["archive_failed"] != archive_filter
        ):
            continue
        records.append(record)

    records.sort(key=lambda item: (item["started"], item["id"]), reverse=True)
    totals = {
        "jobs": len(records),
        "duration_ms": sum(item["duration_ms"] for item in records),
        "repairs": sum(item["repairs"] for item in records),
        # failures stores retry depth; count retry jobs instead of summing depths.
        "failures": sum(1 for item in records if item["failures"] > 0),
        "tokens": {},
    }
    for item in records:
        for key, value in (item["tokens"] or {}).items():
            totals["tokens"][key] = totals["tokens"].get(key, 0) + value

    page = records[offset : offset + limit]
    response = {"jobs": page, "total": len(records), "totals": totals}
    next_offset = offset + len(page)
    if next_offset < len(records):
        response["next"] = next_offset
    return response
