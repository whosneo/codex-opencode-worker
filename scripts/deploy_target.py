"""Apply a verified source tree to a deployment target over stdin JSON."""

import base64
import binascii
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

ROOT = Path.home() / ".local/state/opencode-worker-v2"
LIMIT = 32 * 1024 * 1024
VERIFY_TIMEOUT = 120
MAX_VERIFY = 16
MAX_ARGS = 64
MAX_ARG_LENGTH = 4096
_SHA = re.compile(r"[0-9a-f]{64}")
_MODES = (420, 493)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


class _Failure(Exception):
    def __init__(self, message, backup=None, rolled_back=None):
        super().__init__(message)
        self.backup = backup
        self.rolled_back = rolled_back


def _git_mode(mode):
    return 0o755 if mode & 0o100 else 0o644


def _write_mode(old, manifest_mode):
    if not old["exists"]:
        return manifest_mode
    current = old["mode"]
    if bool(current & 0o100) == bool(manifest_mode & 0o100):
        return current
    if manifest_mode & 0o111:
        return current | ((current & 0o444) >> 2)
    return current & ~0o111


def _parts(rel):
    if not isinstance(rel, str) or not rel or "\0" in rel:
        raise _Failure("Invalid path")
    if rel.startswith("/") or os.path.isabs(rel):
        raise _Failure("Invalid path")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _Failure("Invalid path")
    if any(part.casefold() == ".git" for part in parts):
        raise _Failure("Invalid path")
    return tuple(parts)


def _check_manifest_paths(base, files):
    origins = {}
    canonical_paths = set()
    ancestors = set()
    for rel in sorted(set(base) | set(files)):
        parts = (files.get(rel) or base.get(rel))["parts"]
        canonical = []
        original = []
        for part in parts:
            canonical.append(unicodedata.normalize("NFC", part).casefold())
            original.append(part)
            key = tuple(canonical)
            prior = origins.get(key)
            if prior is not None and prior != tuple(original):
                raise _Failure("Conflicting paths")
            origins[key] = tuple(original)
        key = tuple(canonical)
        canonical_paths.add(key)
        for index in range(1, len(key)):
            ancestors.add(key[:index])
    if canonical_paths & ancestors:
        raise _Failure("Conflicting paths")


def _hash_file(path):
    digest = hashlib.sha256()
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        raise _Failure("Target file unavailable") from None
    try:
        with os.fdopen(fd, "rb") as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        raise _Failure("Target file unavailable") from None
    return digest.hexdigest()


def _read_file(path):
    fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        return stream.read()


def _parse_request(request):
    keys = {"action", "target", "base", "files", "revision", "verify"}
    if not isinstance(request, dict) or set(request) != keys:
        raise _Failure("Invalid deployment request")
    action = request["action"]
    if action not in ("plan", "apply"):
        raise _Failure("Invalid deployment action")
    raw_target = request["target"]
    if not isinstance(raw_target, str) or not raw_target or "\0" in raw_target:
        raise _Failure("Invalid target")
    expanded = os.path.expanduser(raw_target)
    if not os.path.isabs(expanded):
        raise _Failure("Invalid target")
    target = Path(os.path.abspath(expanded))
    if target.parent == target:
        raise _Failure("Invalid target")
    try:
        info = os.lstat(str(target))
    except OSError:
        raise _Failure("Target does not exist") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise _Failure("Target is not a directory")

    revision = request["revision"]
    if not isinstance(revision, str) or not revision or "\0" in revision:
        raise _Failure("Invalid revision")

    if not isinstance(request["base"], dict) or not isinstance(request["files"], dict):
        raise _Failure("Invalid source manifest")

    base = {}
    for rel, meta in request["base"].items():
        parts = _parts(rel)
        if not isinstance(meta, dict) or set(meta) != {"sha256", "mode"}:
            raise _Failure("Invalid base entry")
        sha, mode = meta["sha256"], meta["mode"]
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise _Failure("Invalid base checksum")
        if isinstance(mode, bool) or not isinstance(mode, int) or mode not in _MODES:
            raise _Failure("Invalid base mode")
        base[rel] = {"parts": parts, "sha256": sha, "mode": mode}

    files = {}
    remaining = LIMIT
    for rel, meta in request["files"].items():
        parts = _parts(rel)
        if not isinstance(meta, dict) or set(meta) != {"data", "sha256", "mode"}:
            raise _Failure("Invalid file entry")
        data, sha, mode = meta["data"], meta["sha256"], meta["mode"]
        if not isinstance(data, str):
            raise _Failure("Invalid source data")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise _Failure("Invalid file checksum")
        if isinstance(mode, bool) or not isinstance(mode, int) or mode not in _MODES:
            raise _Failure("Invalid file mode")
        if len(data) > 4 * ((remaining + 2) // 3):
            raise _Failure("Source tree exceeds 32 MiB")
        try:
            decoded = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise _Failure("Invalid source encoding") from None
        if len(decoded) > remaining:
            raise _Failure("Source tree exceeds 32 MiB")
        remaining -= len(decoded)
        if hashlib.sha256(decoded).hexdigest() != sha:
            raise _Failure("Source checksum mismatch")
        files[rel] = {"parts": parts, "data": decoded, "sha256": sha, "mode": mode}

    _check_manifest_paths(base, files)

    if not isinstance(request["verify"], list) or len(request["verify"]) > MAX_VERIFY:
        raise _Failure("verify must be a list of at most 16 commands")
    verify = []
    for argv in request["verify"]:
        if not isinstance(argv, list) or not 1 <= len(argv) <= MAX_ARGS:
            raise _Failure("verify must be a non-empty argv array")
        if not all(
            isinstance(arg, str)
            and len(arg) <= MAX_ARG_LENGTH
            and "\0" not in arg
            for arg in argv
        ):
            raise _Failure("verify argv must contain strings")
        if not argv[0].strip():
            raise _Failure("verify command requires an executable")
        verify.append(list(argv))
    return action, target, base, files, revision, verify


def _inspect_path(target, parts):
    current = target
    for part in parts[:-1]:
        current = current / part
        try:
            info = os.lstat(str(current))
        except FileNotFoundError:
            return {"exists": False}
        except OSError:
            raise _Failure("Target path unavailable") from None
        if stat.S_ISLNK(info.st_mode):
            raise _Failure("Parent path is a symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise _Failure("Parent path is not a directory")
    path = current / parts[-1]
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return {"exists": False}
    except OSError:
        raise _Failure("Target path unavailable") from None
    if stat.S_ISLNK(info.st_mode):
        raise _Failure("Symbolic links are not supported")
    if not stat.S_ISREG(info.st_mode):
        raise _Failure("Target path is not a regular file")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o7000:
        raise _Failure("Unsupported special target mode")
    return {
        "exists": True,
        "path": str(path),
        "sha256": _hash_file(path),
        "mode": mode,
    }


def _inspect(target, base, files):
    states = {}
    changed = []
    removed = []
    for rel in sorted(set(base) | set(files)):
        old = base.get(rel)
        new = files.get(rel)
        parts = (old or new)["parts"]
        state = _inspect_path(target, parts)
        states[rel] = state
        if old is not None and new is not None:
            if not state["exists"]:
                raise _Failure("Target content drift")
            mode = _git_mode(state["mode"])
            if state["sha256"] == new["sha256"] and mode == new["mode"]:
                continue
            if state["sha256"] == old["sha256"] and mode == old["mode"]:
                changed.append(rel)
            else:
                raise _Failure("Target content drift")
        elif old is not None:
            if not state["exists"]:
                continue
            if (
                state["sha256"] == old["sha256"]
                and _git_mode(state["mode"]) == old["mode"]
            ):
                removed.append(rel)
            else:
                raise _Failure("Target content drift")
        else:
            if not state["exists"]:
                changed.append(rel)
            elif (
                state["sha256"] == new["sha256"]
                and _git_mode(state["mode"]) == new["mode"]
            ):
                continue
            else:
                raise _Failure("New path conflict")
    return states, changed, removed


def _lock_target(target):
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_DIRECTORY
    try:
        fd = os.open(str(target), flags)
    except OSError:
        raise _Failure("Target lock unavailable") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        if isinstance(exc, BlockingIOError) or exc.errno in (
            errno.EAGAIN,
            errno.EACCES,
            getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
        ):
            raise _Failure("Another deployment is in progress") from None
        raise _Failure("Target lock unavailable") from None
    return fd


def _unlock_target(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _active_task(root=None):
    folder = ROOT if root is None else root
    try:
        entries = list(Path(folder).iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.endswith(".lock"):
            continue
        try:
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            fd = os.open(str(entry), os.O_RDONLY | _O_NOFOLLOW)
        except OSError:
            continue
        try:
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if isinstance(exc, BlockingIOError) or exc.errno in (
                        errno.EAGAIN,
                        errno.EACCES,
                        getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
                    ):
                        return True
                    continue
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        except OSError:
            continue
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return False


def _backup_file(source, destination, sha256, mode):
    try:
        os.makedirs(str(destination.parent), mode=0o700, exist_ok=True)
        fd = os.open(str(source), os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        raise _Failure("Backup failed") from None
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "rb") as source_stream:
            with destination.open("xb") as destination_stream:
                while True:
                    chunk = source_stream.read(65536)
                    if not chunk:
                        break
                    digest.update(chunk)
                    destination_stream.write(chunk)
                destination_stream.flush()
                os.fsync(destination_stream.fileno())
        os.chmod(str(destination), mode)
    except OSError:
        raise _Failure("Backup failed") from None
    if digest.hexdigest() != sha256:
        raise _Failure("Target changed during deployment")


def _ensure_parents(target, parts, created):
    current = target
    for part in parts[:-1]:
        current = current / part
        try:
            info = os.lstat(str(current))
        except FileNotFoundError:
            try:
                os.mkdir(str(current), 0o755)
            except FileExistsError:
                info = os.lstat(str(current))
            except OSError:
                raise _Failure("Cannot create parent directory") from None
            else:
                created.append(str(current))
                continue
        except OSError:
            raise _Failure("Target path unavailable") from None
        if stat.S_ISLNK(info.st_mode):
            raise _Failure("Parent path is a symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise _Failure("Parent path is not a directory")


def _matches_state(state, current):
    if not state["exists"]:
        return not current["exists"]
    return (
        current["exists"]
        and state["sha256"] == current.get("sha256")
        and state["mode"] == current.get("mode")
    )


def _recheck_path(target, parts, state):
    current = _inspect_path(target, parts)
    if not _matches_state(state, current):
        raise _Failure("Target changed during deployment")


def _write_atomic(path, data, mode):
    parent = os.path.dirname(path)
    try:
        fd, temporary = tempfile.mkstemp(prefix=".deploy-", dir=parent)
    except OSError:
        raise _Failure("Write failed") from None
    open_fd = True
    try:
        stream = os.fdopen(fd, "wb")
        open_fd = False
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        temporary = None
    except OSError:
        raise _Failure("Write failed") from None
    finally:
        if open_fd:
            try:
                os.close(fd)
            except OSError:
                pass
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _run_verify(argv, target):
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(target),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError):
        raise _Failure("Verification failed to start") from None
    try:
        rc = proc.wait(timeout=VERIFY_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        raise _Failure("Verification timed out") from None
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        raise
    if rc != 0:
        raise _Failure("Verification failed")
    return rc


def _verify(target, commands):
    verification = []
    for argv in commands:
        rc = _run_verify(argv, target)
        verification.append({"argv": list(argv), "returncode": rc})
    return verification


def _rollback(target, touched, created):
    ok = True
    for parts, old, backup_file, expected in reversed(touched):
        path = target.joinpath(*parts)
        try:
            current = _inspect_path(target, parts)
        except Exception:
            ok = False
            continue
        if not _matches_state(expected, current):
            ok = False
            continue
        try:
            if old["exists"]:
                data = _read_file(backup_file)
                _ensure_parents(target, parts, [])
                _write_atomic(str(path), data, old["mode"])
            else:
                os.unlink(str(path))
        except Exception:
            ok = False
    for directory in reversed(created):
        try:
            os.rmdir(directory)
        except OSError:
            pass
    return ok


def _apply(target, base, files, states, changed, removed, verify):
    backup_root = None
    touched = []
    created = []
    try:
        try:
            backup_root = Path(
                tempfile.mkdtemp(prefix="deploy-backup-", dir=str(target.parent))
            )
        except OSError:
            raise _Failure("Backup failed") from None
        for rel in sorted(base):
            state = states[rel]
            if not state["exists"]:
                continue
            _backup_file(
                state["path"],
                backup_root.joinpath(*base[rel]["parts"]),
                state["sha256"],
                state["mode"],
            )
        for rel in changed:
            entry = files[rel]
            old = states[rel]
            mode = _write_mode(old, entry["mode"])
            _ensure_parents(target, entry["parts"], created)
            _recheck_path(target, entry["parts"], old)
            _write_atomic(
                str(target.joinpath(*entry["parts"])),
                entry["data"],
                mode,
            )
            backup = (
                backup_root.joinpath(*base[rel]["parts"]) if old["exists"] else None
            )
            expected = {
                "exists": True,
                "sha256": entry["sha256"],
                "mode": mode,
            }
            touched.append((entry["parts"], old, backup, expected))
        for rel in removed:
            old = states[rel]
            parts = base[rel]["parts"]
            _recheck_path(target, parts, old)
            try:
                os.unlink(str(target.joinpath(*parts)))
            except OSError:
                raise _Failure("Deletion failed") from None
            touched.append(
                (parts, old, backup_root.joinpath(*parts), {"exists": False})
            )
        return backup_root, _verify(target, verify)
    except BaseException as exc:
        rolled = _rollback(target, touched, created)
        backup = str(backup_root) if backup_root is not None else None
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        message = str(exc) if isinstance(exc, _Failure) else "Deployment failed"
        raise _Failure(message, backup=backup, rolled_back=rolled) from None


def handle(request):
    lock_fd = None
    try:
        action, target, base, files, revision, verify = _parse_request(request)
        if action == "apply":
            if _active_task():
                raise _Failure("Active task in progress")
            lock_fd = _lock_target(target)
        states, changed, removed = _inspect(target, base, files)
        if not changed and not removed:
            verification = _verify(target, verify) if action == "apply" else []
            return {
                "status": "unchanged",
                "changed": [],
                "removed": [],
                "revision": revision,
                "backup": None,
                "verification": verification,
            }
        if action == "plan":
            return {
                "status": "planned",
                "changed": changed,
                "removed": removed,
                "revision": revision,
                "backup": None,
                "verification": [],
            }
        backup, verification = _apply(
            target, base, files, states, changed, removed, verify
        )
        return {
            "status": "applied",
            "changed": changed,
            "removed": removed,
            "revision": revision,
            "backup": str(backup),
            "verification": verification,
        }
    except _Failure as exc:
        result = {"error": str(exc)}
        if exc.backup is not None:
            result["backup"] = exc.backup
        if exc.rolled_back is not None:
            result["rolled_back"] = exc.rolled_back
        return result
    except Exception:
        return {"error": "Deployment failed"}
    finally:
        _unlock_target(lock_fd)


def main():
    try:
        request = json.loads(sys.stdin.read())
        result = handle(request)
    except (OSError, ValueError, UnicodeError):
        result = {"error": "Invalid deployment request"}
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 1 if "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
