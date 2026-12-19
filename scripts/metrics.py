"""Per-day, per-tool MCP call counters without storing payloads."""

import fcntl
import json
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path

import policy

RETENTION_DAYS = 30
STATS = ("calls", "errors", "response_bytes", "diff_bytes")
TOOLS = frozenset(
    {
        "delegate",
        "result",
        "cancel",
        "jobs",
        "usage",
        "models",
        "review",
        "collect",
        "gather",
        "integrate",
        "hosts",
        "parallel",
    }
)
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _today():
    return date.today()


def _diff_bytes(name, data):
    if name not in ("review", "gather") or not isinstance(data, dict):
        return 0
    diff = data.get("diff")
    if not isinstance(diff, str):
        return 0
    try:
        return len(diff.encode("utf-8"))
    except UnicodeEncodeError:
        return 0


def _load(path):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result = {}
    for name, entry in raw.items():
        if name not in TOOLS or not isinstance(entry, dict):
            continue
        stats = {}
        for key in STATS:
            value = entry.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                value = 0
            stats[key] = value
        result[name] = stats
    return result


def _save(folder, day, stats):
    target = folder / (day + ".json")
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=str(folder))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:
            os.chmod(temporary, 0o600)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with stream:
            json.dump(stats, stream, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, str(target))
        temporary = None
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _prune(folder, today):
    cutoff = today - timedelta(days=RETENTION_DAYS)
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for entry in entries:
        name = entry.name
        if not name.endswith(".json"):
            continue
        day = name[:-5]
        if not _DAY.fullmatch(day):
            continue
        try:
            value = date.fromisoformat(day)
        except ValueError:
            continue
        if value <= cutoff:
            try:
                entry.unlink()
            except OSError:
                pass


def record(root, name, data, size, error=False):
    """Count one MCP call; never persist data, parameters or failures."""
    try:
        if name not in TOOLS:
            return
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return
        if not isinstance(root, (str, os.PathLike)):
            return
        today = _today()
        day = today.isoformat()
        diff = _diff_bytes(name, data)
        failed = 1 if error else 0
        folder = Path(root) / "metrics"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (folder / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            stats = _load(folder / (day + ".json"))
            entry = stats.setdefault(name, {key: 0 for key in STATS})
            entry["calls"] += 1
            entry["errors"] += failed
            entry["response_bytes"] += size
            entry["diff_bytes"] += diff
            _save(folder, day, stats)
            _prune(folder, today)
    except Exception:
        pass


def read(root, day=None):
    """Return per-tool counters for one local day, defaulting to today."""
    today = _today()
    day = today.isoformat() if day is None else policy._validate_day(day)
    value = date.fromisoformat(day)
    if value <= today - timedelta(days=RETENTION_DAYS):
        return {}
    try:
        if not isinstance(root, (str, os.PathLike)):
            return {}
        return _load(Path(root) / "metrics" / (day + ".json"))
    except Exception:
        return {}
