"""Private, bounded local cache for combined gather patches."""

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from pathlib import Path

TTL = 24 * 3600
MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 32
MAX_PATCH = 32 * 1024 * 1024
HEADER_MAX = 64 * 1024

_TOKEN = re.compile(r"[0-9a-f]{64}")
_MAGIC = b"OCW-GATHER-1\n"


def _scope(meta):
    if not isinstance(meta, dict):
        raise ValueError("Cache scope must be an object")
    cwd, base, ids = meta.get("cwd"), meta.get("base"), meta.get("ids")
    if not isinstance(cwd, str) or not isinstance(base, str):
        raise ValueError("Cache scope requires cwd and base")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 4
        or any(not isinstance(job, str) for job in ids)
    ):
        raise ValueError("Cache scope requires 1-4 job IDs")
    try:
        return json.dumps(
            {"cwd": cwd, "base": base, "ids": ids},
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
    except (TypeError, UnicodeEncodeError):
        raise ValueError("Invalid cache scope") from None


def _token(scope, patch):
    digest = hashlib.sha256()
    digest.update(b"opencode-worker-gather-cache-v1\0")
    digest.update(len(scope).to_bytes(8, "big"))
    digest.update(scope)
    digest.update(patch)
    return digest.hexdigest()


def _check_token(token):
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError("Invalid cache token")
    return token


def _time(now):
    value = time.time() if now is None else now
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Invalid cache time")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Invalid cache time")
    return value


def _root(value, create):
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError("Cache root must be a path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Cache root must be an absolute path")
    if create:
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError("Cache directory unavailable") from exc
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        if not create:
            return None
        raise ValueError("Cache directory unavailable") from None
    except OSError as exc:
        raise ValueError("Cache directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Cache root must be a real directory")
    if info.st_uid != os.geteuid():
        raise ValueError("Cache root owner mismatch")
    if stat.S_IMODE(info.st_mode) & 0o077:
        if not create:
            raise ValueError("Cache directory is not private")
        try:
            os.chmod(str(path), 0o700)
        except OSError as exc:
            raise ValueError("Cache directory is not private") from exc
    return path


def _remove(path):
    try:
        os.unlink(str(path))
    except OSError:
        pass


def _prune(root, now):
    entries = []
    for child in root.iterdir():
        name = child.name
        temporary = name.startswith(".tmp-")
        if not temporary and not _TOKEN.fullmatch(name):
            continue
        try:
            info = os.lstat(str(child))
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if now - info.st_mtime > TTL:
            _remove(child)
            continue
        if not temporary:
            entries.append([info.st_mtime, info.st_size, child])
    return entries


def store(root, meta, patch, now=None):
    """Atomically cache patch for meta and return its cache token."""
    if not isinstance(patch, bytes):
        raise ValueError("Patch must be bytes")
    if len(patch) > MAX_PATCH:
        raise ValueError("Patch exceeds cache size limit")
    now = _time(now)
    scope = _scope(meta)
    header = {
        "version": 1,
        "cwd": meta["cwd"],
        "base": meta["base"],
        "ids": list(meta["ids"]),
        "sha256": hashlib.sha256(patch).hexdigest(),
        "bytes": len(patch),
        "created": now,
    }
    encoded = json.dumps(
        header, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    ).encode("ascii")
    if len(encoded) > HEADER_MAX:
        raise ValueError("Cache header exceeds size limit")
    raw = _MAGIC + encoded + b"\n" + patch
    if len(raw) > MAX_BYTES or len(raw) > MAX_PATCH + HEADER_MAX + 1 + len(_MAGIC):
        raise ValueError("Cache entry exceeds size limit")
    token = _token(scope, patch)
    root = _root(root, True)

    entries = [item for item in _prune(root, now) if item[2].name != token]
    total = sum(item[1] for item in entries)
    while len(entries) >= MAX_ENTRIES or total + len(raw) > MAX_BYTES:
        if not entries:
            raise ValueError("Cache entry exceeds size limit")
        oldest = min(entries, key=lambda item: (item[0], item[2].name))
        entries.remove(oldest)
        total -= oldest[1]
        _remove(oldest[2])

    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=str(root))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:
            os.chmod(temporary, 0o600)
        stream = os.fdopen(fd, "wb")
        fd = -1
        with stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.utime(temporary, (now, now))
        os.replace(temporary, str(root / token))
        temporary = None
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary is not None:
            _remove(temporary)
    return token


def load(root, token, meta, now=None):
    """Return a cached patch for token and meta, or None if missing/expired."""
    token = _check_token(token)
    scope = _scope(meta)
    now = _time(now)
    root = _root(root, False)
    if root is None:
        return None
    target = root / token
    try:
        before = os.lstat(str(target))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("Cache entry unavailable") from exc
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Cache entry must be a regular file")
    if before.st_uid != os.geteuid():
        raise ValueError("Cache entry owner mismatch")
    if stat.S_IMODE(before.st_mode) & 0o077:
        raise ValueError("Cache entry is not private")
    limit = MAX_PATCH + HEADER_MAX + 1 + len(_MAGIC)
    if before.st_size > limit:
        raise ValueError("Cache entry exceeds size limit")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("Cache entry unavailable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Cache entry must be a regular file")
        if info.st_uid != os.geteuid():
            raise ValueError("Cache entry owner mismatch")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Cache entry is not private")
        if info.st_size > limit:
            raise ValueError("Cache entry exceeds size limit")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(limit + 1)
    except OSError as exc:
        raise ValueError("Cache entry unavailable") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > limit or not raw.startswith(_MAGIC):
        raise ValueError("Invalid cache entry")
    end = raw.find(b"\n", len(_MAGIC))
    if end < 0 or end - len(_MAGIC) > HEADER_MAX:
        raise ValueError("Invalid cache header")
    try:
        header = json.loads(raw[len(_MAGIC):end].decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("Invalid cache header") from None
    if not isinstance(header, dict) or header.get("version") != 1:
        raise ValueError("Invalid cache header")
    try:
        header_scope = _scope(header)
    except ValueError:
        raise ValueError("Invalid cache header") from None
    if header_scope != scope:
        raise ValueError("Cache entry does not match requested jobs")
    created = header.get("created")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        raise ValueError("Invalid cache header")
    if not math.isfinite(created):
        raise ValueError("Invalid cache header")
    if now - created > TTL:
        _remove(target)
        return None
    digest = header.get("sha256")
    size = header.get("bytes")
    if not isinstance(digest, str) or not _TOKEN.fullmatch(digest):
        raise ValueError("Invalid cache header")
    if isinstance(size, bool) or not isinstance(size, int):
        raise ValueError("Invalid cache header")
    patch = raw[end + 1:]
    if len(patch) != size or hashlib.sha256(patch).hexdigest() != digest:
        raise ValueError("Corrupt cache entry")
    if _token(scope, patch) != token:
        raise ValueError("Cache token mismatch")
    return patch
