"""Plan or apply Git source deployments to local or allowed SSH hosts."""

import argparse
import base64
import errno
import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
import unicodedata
from pathlib import Path

import control
import remote
import verify as verification

LIMIT = 32 * 1024 * 1024
DEFAULT_TARGET = "~/Projects/codex-opencode-worker"
DEFAULT_VERIFY = ["python3", "-B", "scripts/smoke.py"]
TARGET = Path(__file__).resolve().with_name("deploy_target.py")
CONNECT_TIMEOUT = 10
PLAN_TIMEOUT = 60
TRANSFER_TIMEOUT = 60
VERIFY_TIMEOUT = 120
MAX_VERIFY = 16
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _env():
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    return env


class DeployError(Exception):
    def __init__(self, message, backup=None, rolled_back=None):
        message = _short(message)
        super().__init__(message)
        self.message = message
        self.backup = backup if isinstance(backup, str) and "\0" not in backup else None
        self.rolled_back = rolled_back if isinstance(rolled_back, bool) else None

    def payload(self):
        data = {"error": self.message}
        if self.backup is not None:
            data["backup"] = self.backup
        if self.rolled_back is not None:
            data["rolled_back"] = self.rolled_back
        return data


def _short(value):
    text = " ".join(str(value).split())
    return text[:240] or "Deployment failed"


def _git(source, *args):
    try:
        proc = subprocess.run(
            ["git", "-C", str(source), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_env(),
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Git command failed") from None
    if proc.returncode:
        raise ValueError("Git command failed")
    return proc.stdout


def _resolve(source, ref):
    if (
        not isinstance(ref, str)
        or not ref
        or ref.startswith("-")
        or "\0" in ref
        or any(char.isspace() or ord(char) < 32 for char in ref)
    ):
        raise ValueError("Invalid revision")
    try:
        data = _git(source, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
        revision = data.decode("ascii").strip()
    except (UnicodeError, ValueError):
        raise ValueError("Cannot resolve revision") from None
    if not revision:
        raise ValueError("Cannot resolve revision")
    return revision


def check_path(path):
    if (
        not isinstance(path, str)
        or not path
        or len(path) > 4096
        or "\0" in path
        or path.startswith("/")
        or path.endswith("/")
    ):
        raise ValueError("Invalid source path")
    parts = path.split("/")
    if any(
        part in ("", ".", "..") or part.casefold() == ".git" for part in parts
    ):
        raise ValueError("Invalid source path")
    return path


def _check_manifest_paths(paths):
    origins = {}
    canonical_paths = set()
    ancestors = set()
    for rel in sorted(set(paths)):
        parts = rel.split("/")
        canonical = []
        original = []
        for part in parts:
            canonical.append(unicodedata.normalize("NFC", part).casefold())
            original.append(part)
            key = tuple(canonical)
            prior = origins.get(key)
            if prior is not None and prior != tuple(original):
                raise ValueError("Conflicting paths")
            origins[key] = tuple(original)
        key = tuple(canonical)
        canonical_paths.add(key)
        for index in range(1, len(key)):
            ancestors.add(key[:index])
    if canonical_paths & ancestors:
        raise ValueError("Conflicting paths")


def _require_clean(source):
    if _git(source, "status", "--porcelain", "--untracked-files=all").strip():
        raise ValueError("Source working tree is not clean")


def _tree_entries(source, commit):
    raw = _git(source, "ls-tree", "-r", "-z", commit)
    entries = []
    seen = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            header, raw_path = record.split(b"\t", 1)
            mode, kind, oid = header.split(b" ")
            path = raw_path.decode("utf-8")
        except (ValueError, UnicodeError):
            raise ValueError("Invalid Git tree entry") from None
        check_path(path)
        modes = {b"100644": 0o644, b"100755": 0o755}
        if kind != b"blob" or mode not in modes:
            raise ValueError("Unsupported symlink or submodule")
        try:
            object_id = oid.decode("ascii")
        except UnicodeError:
            raise ValueError("Invalid Git tree entry") from None
        if path in seen or not object_id:
            raise ValueError("Invalid Git tree entry")
        seen.add(path)
        entries.append((path, modes[mode], object_id))
    entries.sort()
    return entries


def _blob(source, object_id, remaining):
    raw = _git(source, "cat-file", "-s", object_id)
    try:
        size = int(raw.decode("ascii").strip())
    except (UnicodeError, ValueError):
        raise ValueError("Invalid Git blob") from None
    if size < 0 or size > remaining:
        raise ValueError("Source files exceed 32 MiB")
    data = _git(source, "cat-file", "blob", object_id)
    if len(data) != size or len(data) > remaining:
        raise ValueError("Invalid Git blob")
    return data


def _tree_manifest(source, entries, hashes, sizes):
    manifest = {}
    total = 0
    for path, mode, object_id in entries:
        data = _blob(source, object_id, LIMIT - total)
        digest = hashlib.sha256(data).hexdigest()
        hashes[object_id] = digest
        sizes[object_id] = len(data)
        total += len(data)
        if total > LIMIT:
            raise ValueError("Source files exceed 32 MiB")
        manifest[path] = {
            "data": base64.b64encode(data).decode("ascii"),
            "sha256": digest,
            "mode": mode,
        }
    return manifest


def _worktree_file(root, path, remaining):
    parts = path.split("/")
    current = root
    for part in parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise ValueError("Cannot read source file") from None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("Unsupported symlink in source")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Invalid source path")
    final = current / parts[-1]
    try:
        info = final.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("Cannot read source file") from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("Unsupported symlink in source")
    if stat.S_ISDIR(info.st_mode):
        raise ValueError("Unsupported directory in source")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Unsupported source file type")
    try:
        fd = os.open(
            str(final),
            os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
        )
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        raise ValueError("Unsupported directory in source") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("Unsupported symlink in source") from None
        raise ValueError("Cannot read source file") from None
    try:
        try:
            opened = os.fstat(fd)
        except OSError:
            raise ValueError("Cannot read source file") from None
        if stat.S_ISLNK(opened.st_mode):
            raise ValueError("Unsupported symlink in source")
        if stat.S_ISDIR(opened.st_mode):
            raise ValueError("Unsupported directory in source")
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("Unsupported source file type")
        if opened.st_size > remaining:
            raise ValueError("Source files exceed 32 MiB")
        try:
            stream = os.fdopen(fd, "rb")
        except OSError:
            raise ValueError("Cannot read source file") from None
        fd = -1
        try:
            with stream:
                data = stream.read(remaining + 1)
        except OSError:
            raise ValueError("Cannot read source file") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(data) > remaining:
        raise ValueError("Source files exceed 32 MiB")
    mode = 0o755 if opened.st_mode & 0o100 else 0o644
    return data, mode


def _sensitive_untracked(path):
    name = path.rsplit("/", 1)[-1].lower()
    return (
        name == ".env"
        or name.startswith(".env.")
        or name.endswith((".log", ".pem", ".key", ".p12", ".pfx"))
        or name in (".ds_store", ".netrc", "credentials", "credentials.json", "secrets.json")
        or name.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "credentials.", "secrets."))
    )


def _working_manifest(source):
    cached = _git(source, "ls-files", "--stage", "-z")
    others = _git(source, "ls-files", "-z", "--others", "--exclude-standard")
    paths = set()
    tracked = set()
    for raw in cached.split(b"\0"):
        if not raw:
            continue
        try:
            header, raw_path = raw.split(b"\t", 1)
            mode, _, stage = header.split(b" ")
            path = raw_path.decode("utf-8")
        except (ValueError, UnicodeError):
            raise ValueError("Invalid source path") from None
        check_path(path)
        if mode == b"160000":
            raise ValueError("Unsupported submodule in source")
        if mode == b"120000":
            raise ValueError("Unsupported symlink in source")
        if mode not in (b"100644", b"100755"):
            raise ValueError("Unsupported source file type")
        if stage != b"0":
            raise ValueError("Unmerged index entry")
        tracked.add(path)
        paths.add(path)
    for raw in others.split(b"\0"):
        if not raw:
            continue
        try:
            path = raw.decode("utf-8")
        except UnicodeError:
            raise ValueError("Invalid source path") from None
        check_path(path)
        if path not in tracked and _sensitive_untracked(path):
            continue
        paths.add(path)
    manifest = {}
    total = 0
    for path in sorted(paths):
        item = _worktree_file(source, path, LIMIT - total)
        if item is None:
            continue
        data, mode = item
        total += len(data)
        if total > LIMIT:
            raise ValueError("Source files exceed 32 MiB")
        manifest[path] = {
            "data": base64.b64encode(data).decode("ascii"),
            "sha256": hashlib.sha256(data).hexdigest(),
            "mode": mode,
        }
    return manifest


def _base_manifest(source, entries, hashes, sizes):
    manifest = {}
    total = 0
    for path, mode, object_id in entries:
        size = sizes.get(object_id)
        digest = hashes.get(object_id)
        if size is None or digest is None:
            data = _blob(source, object_id, LIMIT - total)
            size = len(data)
            sizes[object_id] = size
            if digest is None:
                digest = hashlib.sha256(data).hexdigest()
                hashes[object_id] = digest
        total += size
        if total > LIMIT:
            raise ValueError("Source files exceed 32 MiB")
        manifest[path] = {"sha256": digest, "mode": mode}
    return manifest


def _verify_commands(values):
    try:
        items = list(values)
    except TypeError:
        raise ValueError("verify must be a list of at most 16 commands") from None
    if len(items) > MAX_VERIFY:
        raise ValueError("verify must be a list of at most 16 commands")
    return [verification.command(item) for item in items]


def parse_verify(raw):
    if not raw:
        return [list(DEFAULT_VERIFY)]
    if len(raw) > MAX_VERIFY:
        raise ValueError("verify must be a list of at most 16 commands")
    commands = []
    for item in raw:
        try:
            value = json.loads(item)
        except (TypeError, ValueError):
            raise ValueError("Invalid verify JSON") from None
        commands.append(verification.command(value))
    return commands


def _require_root(root):
    try:
        raw = _git(root, "rev-parse", "--show-toplevel")
    except ValueError:
        raise ValueError("Source repository not found") from None
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    try:
        top = Path(os.fsdecode(raw))
        if not raw or not top.is_absolute():
            raise ValueError
        top = top.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Source repository not found") from None
    if top != root:
        raise ValueError("Source must be the Git repository root")


def build_request(source, target, base="HEAD", working_tree=False, verify=None):
    if not isinstance(target, str) or not target or "\0" in target:
        raise ValueError("Invalid target path")
    if verify is None:
        verify = [list(DEFAULT_VERIFY)]
    commands = _verify_commands(verify)
    try:
        root = Path(source).expanduser()
        if not root.is_dir():
            raise ValueError
        root = root.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Source repository not found") from None
    _require_root(root)
    base_commit = _resolve(root, base)
    revision = _resolve(root, "HEAD")
    hashes = {}
    sizes = {}
    base_entries = _tree_entries(root, base_commit)
    if working_tree:
        manifest_base = _base_manifest(root, base_entries, hashes, sizes)
        manifest_files = _working_manifest(root)
    else:
        file_entries = (
            base_entries if base_commit == revision else _tree_entries(root, revision)
        )
        _require_clean(root)
        manifest_files = _tree_manifest(root, file_entries, hashes, sizes)
        manifest_base = _base_manifest(root, base_entries, hashes, sizes)
    _check_manifest_paths(set(manifest_base) | set(manifest_files))
    return {
        "action": "plan",
        "target": target,
        "base": manifest_base,
        "files": manifest_files,
        "revision": revision,
        "verify": commands,
    }


def load_target():
    path = Path(TARGET)
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError
        code = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        raise ValueError("Target script unavailable") from None
    if not code.strip():
        raise ValueError("Target script unavailable")
    return code


def _error_from_reply(reply):
    error = reply.get("error")
    message = _short(error) if isinstance(error, str) and error.strip() else "Target error"
    return DeployError(message, reply.get("backup"), reply.get("rolled_back"))


def _paths(value):
    if not isinstance(value, list):
        raise ValueError("Invalid target response")
    result = []
    for path in value:
        try:
            result.append(check_path(path))
        except ValueError:
            raise ValueError("Invalid target response") from None
    return result


def validate_reply(reply, action):
    if not isinstance(reply, dict):
        raise ValueError("Invalid target response")
    if "error" in reply:
        raise _error_from_reply(reply)
    status = reply.get("status")
    allowed = ("planned", "unchanged") if action == "plan" else ("applied", "unchanged")
    if status not in allowed:
        raise ValueError("Invalid target response")
    changed = _paths(reply.get("changed"))
    removed = _paths(reply.get("removed"))
    revision = reply.get("revision")
    if not isinstance(revision, str) or not revision or len(revision) > 256:
        raise ValueError("Invalid target response")
    backup = reply.get("backup")
    if backup is not None and (
        not isinstance(backup, str) or len(backup) > 4096 or "\0" in backup
    ):
        raise ValueError("Invalid target response")
    items = reply.get("verification")
    if not isinstance(items, list) or len(items) > MAX_VERIFY:
        raise ValueError("Invalid target response")
    checks = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid target response")
        try:
            argv = verification.command(item.get("argv"))
        except ValueError:
            raise ValueError("Invalid target response") from None
        returncode = item.get("returncode")
        if isinstance(returncode, bool) or not isinstance(returncode, int):
            raise ValueError("Invalid target response")
        checks.append({"argv": argv, "returncode": returncode})
    return {
        "status": status,
        "changed": changed,
        "removed": removed,
        "revision": revision,
        "backup": backup,
        "verification": checks,
    }


def _decode_output(proc, action):
    try:
        data = json.loads(proc.stdout)
    except (TypeError, ValueError):
        if proc.returncode != 0:
            raise DeployError("Target command failed") from None
        raise DeployError("Invalid target response") from None
    if isinstance(data, dict) and "error" in data:
        raise _error_from_reply(data)
    if proc.returncode != 0:
        raise DeployError("Target command failed")
    try:
        return validate_reply(data, action)
    except ValueError as exc:
        raise DeployError(exc) from None


def command_for(host, code):
    if host == "local":
        return [sys.executable, "-B", "-c", code]
    if (
        not isinstance(host, str)
        or not host
        or host.startswith("-")
        or any(char.isspace() or ord(char) < 32 for char in host)
    ):
        raise DeployError("Invalid host")
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=" + str(CONNECT_TIMEOUT),
        host,
        "python3 -B -c " + shlex.quote(code),
    ]


def _call_timeout(request, action):
    if action == "plan":
        return PLAN_TIMEOUT
    verify = request.get("verify", [])
    count = len(verify) if isinstance(verify, list) else 0
    return TRANSFER_TIMEOUT + count * VERIFY_TIMEOUT


def invoke(host, request, code, action):
    argv = command_for(host, code)
    payload = json.dumps(request, separators=(",", ":"))
    try:
        proc = subprocess.run(
            argv,
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            timeout=_call_timeout(request, action),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise DeployError(
            "Target request timed out; target result is uncertain, "
            "check target state (no automatic retry)"
        ) from None
    except UnicodeError:
        raise DeployError("Invalid target response") from None
    except (OSError, subprocess.SubprocessError):
        raise DeployError("Cannot start target command") from None
    return _decode_output(proc, action)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--host", action="append", default=[])
    result.add_argument("--target", default=DEFAULT_TARGET)
    result.add_argument(
        "--source", default=str(Path(__file__).resolve().parent.parent)
    )
    result.add_argument("--base", default="HEAD")
    result.add_argument("--working-tree", action="store_true")
    result.add_argument("--apply", action="store_true")
    result.add_argument("--verify", action="append", default=[])
    return result


def _emit(data):
    print(json.dumps(data, separators=(",", ":")), flush=True)


def _run(hosts, request, code, apply):
    for host in hosts:
        item = dict(request, action="plan")
        try:
            reply = invoke(host, item, code, "plan")
        except Exception as exc:  # noqa: BLE001
            error = exc if isinstance(exc, DeployError) else DeployError(exc)
            _emit(dict({"host": host, "action": "plan"}, **error.payload()))
            return 1
        _emit(dict({"host": host, "action": "plan"}, **reply))
    if not apply:
        return 0
    for host in hosts:
        item = dict(request, action="apply")
        try:
            reply = invoke(host, item, code, "apply")
        except Exception as exc:  # noqa: BLE001
            error = exc if isinstance(exc, DeployError) else DeployError(exc)
            _emit(dict({"host": host, "action": "apply"}, **error.payload()))
            return 1
        _emit(dict({"host": host, "action": "apply"}, **reply))
    return 0


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        control.configure()
        allowed = ["local", *remote.hosts()]
        requested = args.host or ["local"]
        hosts = []
        for host in requested:
            if host not in allowed:
                raise ValueError("Host not allowed")
            if host not in hosts:
                hosts.append(host)
        commands = parse_verify(args.verify)
        request = build_request(
            args.source,
            args.target,
            args.base,
            args.working_tree,
            commands,
        )
        code = load_target()
    except Exception as exc:  # noqa: BLE001
        _emit({"error": _short(exc)})
        return 1
    return _run(hosts, request, code, args.apply)


if __name__ == "__main__":
    sys.exit(main())
