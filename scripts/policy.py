"""Conservative model routing and local usage aggregation."""

import json
import math
import os
import re
from datetime import date, datetime
from pathlib import Path

MODELS = ("flash", "pro")

COMPLEX_KEYWORDS = {
    "debugging": (
        "hard debugging",
        "hard debug",
        "hard bug",
        "hard to debug",
        "difficult debugging",
        "difficult debug",
        "complex debugging",
        "complex debug",
        "deep debugging",
        "root cause",
        "root-cause",
        "subtle bug",
        "tricky bug",
        "heisenbug",
        "flaky test",
        "flaky tests",
        "intermittent failure",
        "intermittent bug",
        "memory leak",
        "memory corruption",
        "use-after-free",
        "segmentation fault",
        "segfault",
        "crash dump",
        "难调试",
        "难以调试",
        "困难调试",
        "复杂调试",
        "深度调试",
        "根因",
        "疑难",
        "棘手",
        "偶现",
        "内存泄漏",
        "内存泄露",
        "段错误",
        "崩溃分析",
    ),
    "concurrency": (
        "concurrency",
        "concurrent",
        "race condition",
        "race conditions",
        "data race",
        "data races",
        "deadlock",
        "deadlocks",
        "livelock",
        "lock contention",
        "thread safety",
        "thread-safe",
        "thread safe",
        "threading",
        "multi-threaded",
        "multi-threading",
        "multithreading",
        "atomicity",
        "mutex",
        "semaphore",
        "并发",
        "竞态",
        "数据竞争",
        "死锁",
        "活锁",
        "线程安全",
        "锁竞争",
        "多线程",
        "原子性",
        "互斥锁",
        "信号量",
    ),
    "architecture": (
        "architecture",
        "architectural",
        "system design",
        "distributed system",
        "distributed systems",
        "microservice",
        "microservices",
        "service mesh",
        "domain modeling",
        "domain model",
        "cross-service",
        "multi-service",
        "跨服务",
        "跨模块",
        "架构",
        "系统设计",
        "分布式",
        "微服务",
        "服务拆分",
        "模块拆分",
        "领域模型",
        "技术选型",
        "整体设计",
    ),
}


def _compile_keywords(words):
    english = sorted((word for word in words if word.isascii()), key=len, reverse=True)
    chinese = tuple(word for word in words if not word.isascii())
    pattern = None
    if english:
        pattern = re.compile(
            r"(?<![a-z0-9])(?:"
            + "|".join(re.escape(word) for word in english)
            + r")(?![a-z0-9])",
            re.IGNORECASE,
        )
    return pattern, chinese


_MATCHERS = tuple(_compile_keywords(words) for words in COMPLEX_KEYWORDS.values())


def route(task, model="auto"):
    """Return flash or pro. Explicit exact models always win."""
    if model == "flash" or model == "pro":
        return model
    if model != "auto":
        raise ValueError("model must be auto, flash, or pro")
    if not isinstance(task, str):
        raise TypeError("task must be a string")
    for pattern, chinese in _MATCHERS:
        if pattern is not None and pattern.search(task):
            return "pro"
        if any(word in task for word in chinese):
            return "pro"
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
