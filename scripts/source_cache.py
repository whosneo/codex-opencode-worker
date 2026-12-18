"""Atomically remember the latest snapshot repository for a source key."""

import os
import re
import stat
import tempfile
from pathlib import Path

_KEY = re.compile(r"[0-9a-f]{64}")
_SNAPSHOT = re.compile(r"snapshot-[A-Za-z0-9._-]+")
_MAX_NAME = 255


def _as_path(value):
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError("path must be a string or Path")
    try:
        return Path(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("path is invalid") from exc


def _parent(value):
    path = _as_path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("parent must be an absolute path without traversal")
    try:
        info = os.lstat(str(path))
    except (OSError, ValueError) as exc:
        raise ValueError("parent must be an existing directory") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("parent must be a directory, not a symlink")
    try:
        path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("parent must be an existing directory") from exc
    return path


def _key(key):
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError("key must be 64 lowercase hexadecimal characters")
    return key


def _pointer(parent, key):
    return parent / (".%s.previous" % key)


def _repo(parent, value):
    path = _as_path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("repo must be an absolute direct child path")
    name = path.name
    if not _SNAPSHOT.fullmatch(name):
        raise ValueError("repo must be named snapshot-*")
    if path.parent != parent:
        raise ValueError("repo must be a direct child of parent")
    try:
        info = os.lstat(str(path))
    except (OSError, ValueError) as exc:
        raise ValueError("repo must be an existing directory") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("repo must be a directory, not a symlink")
    try:
        real_parent = parent.resolve(strict=True)
        real_repo = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("repo must be an existing directory") from exc
    if real_repo.parent != real_parent or real_repo.name != name:
        raise ValueError("repo must be a direct child of parent")
    return path


def previous(parent, key):
    """Return the remembered snapshot repository for key, or None."""
    try:
        parent = _parent(parent)
        key = _key(key)
    except ValueError:
        return None
    target = _pointer(parent, key)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        before = os.lstat(str(target))
        if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_NAME:
            return None
        fd = os.open(str(target), flags)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_NAME:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(_MAX_NAME + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > _MAX_NAME:
        return None
    try:
        name = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not _SNAPSHOT.fullmatch(name):
        return None
    try:
        return _repo(parent, parent / name)
    except ValueError:
        return None


def remember(parent, key, repo):
    """Atomically point key at repo, which must be a direct snapshot-* child."""
    parent = _parent(parent)
    key = _key(key)
    repo = _repo(parent, repo)
    target = _pointer(parent, key)
    try:
        info = os.lstat(str(target))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise ValueError("pointer path is invalid") from exc
    else:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("pointer path must be a regular file")

    data = repo.name.encode("ascii")
    fd, temporary = tempfile.mkstemp(
        prefix=".%s." % key, suffix=".tmp", dir=str(parent)
    )
    try:
        stream = os.fdopen(fd, "wb")
        fd = -1
        with stream:
            stream.write(data)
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
            except FileNotFoundError:
                pass
