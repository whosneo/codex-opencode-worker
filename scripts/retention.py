"""Read-only safety checks for disposable Git worktrees and snapshots."""

import os
import re
import stat
import subprocess
from pathlib import Path

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_MARKERS = (
    "AM_HEAD",
    "AUTO_MERGE",
    "BISECT_EXPECTED_REV",
    "BISECT_LOG",
    "BISECT_NAMES",
    "BISECT_START",
    "BISECT_TERMS",
    "CHERRY_PICK_HEAD",
    "FETCH_HEAD",
    "MERGE_HEAD",
    "MERGE_MODE",
    "MERGE_MSG",
    "REBASE_HEAD",
    "REVERT_HEAD",
    "SQUASH_MSG",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
)


def _env():
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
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


def _git(repo, *args, env):
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _path(repo):
    if not isinstance(repo, (str, os.PathLike)):
        raise ValueError("repo must be a path")
    path = Path(repo)
    if not path.is_absolute() or ".." in path.parts or not path.is_dir():
        raise ValueError("repo must be an absolute directory")
    return path


def _dir(repo, option, env):
    result = _git(repo, "rev-parse", option, env=env)
    if result.returncode:
        raise ValueError("git directory is unavailable")
    path = Path(os.fsdecode(result.stdout.rstrip(b"\r\n")))
    if not path.is_absolute():
        path = repo / path
    return path.resolve()


def _reflogs_ok(logs, base):
    if not os.path.lexists(str(logs)):
        return True
    info = os.lstat(str(logs))
    if not stat.S_ISDIR(info.st_mode):
        return False
    allowed = {b"0" * len(base), base.encode("ascii")}
    for root, dirs, files in os.walk(str(logs), followlinks=False):
        for name in dirs:
            if not stat.S_ISDIR(os.lstat(os.path.join(root, name)).st_mode):
                return False
        for name in files:
            path = os.path.join(root, name)
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                return False
            with open(path, "rb") as stream:
                data = stream.read()
            for line in data.splitlines():
                fields = line.split(b" ", 2)
                if (
                    len(fields) < 3
                    or fields[0] not in allowed
                    or fields[1] not in allowed
                ):
                    return False
    return True


def _clean(repo, base, *, allow_changes=False):
    if not isinstance(base, str) or not _SHA.fullmatch(base):
        return False
    repo = _path(repo)
    env = _env()
    result = _git(repo, "rev-parse", "--show-toplevel", env=env)
    if result.returncode:
        return False
    top = os.path.realpath(os.fsdecode(result.stdout.rstrip(b"\r\n")))
    if top != os.path.realpath(str(repo)):
        return False
    result = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", env=env)
    if result.returncode or result.stdout.strip() != base.encode("ascii"):
        return False
    result = _git(repo, "symbolic-ref", "-q", "HEAD", env=env)
    if result.returncode != 1 or result.stdout:
        return False
    result = _git(repo, "for-each-ref", "--format=%(refname)", env=env)
    if result.returncode or result.stdout:
        return False
    result = _git(repo, "stash", "list", env=env)
    if result.returncode or result.stdout:
        return False
    flags = _git(repo, "ls-files", "-v", "-z", env=env)
    if flags.returncode or any(row and not row.startswith(b"H ") for row in flags.stdout.split(b"\0")):
        return False
    if not allow_changes:
        result = _git(
            repo,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignored",
            "--ignore-submodules=none",
            env=env,
        )
        if result.returncode or result.stdout:
            return False
    gitdir = _dir(repo, "--absolute-git-dir", env)
    if os.path.lexists(str(gitdir / "locked")):
        return False
    common = _dir(repo, "--git-common-dir", env)
    for directory in (gitdir, common):
        if any(os.path.lexists(str(directory / name)) for name in _MARKERS):
            return False
        orig = directory / "ORIG_HEAD"
        if os.path.lexists(str(orig)):
            if not stat.S_ISREG(os.lstat(str(orig)).st_mode):
                return False
            if orig.read_bytes().strip() != base.encode("ascii"):
                return False
        for name in os.listdir(str(directory)):
            if name.endswith(".lock"):
                return False
    seen = set()
    for directory in (gitdir, common):
        key = os.path.realpath(str(directory / "logs"))
        if key not in seen:
            seen.add(key)
            if not _reflogs_ok(directory / "logs", base):
                return False
    return True


def clean(repo, base):
    """Return whether repo is a clean, detached checkout of base."""
    try:
        return _clean(repo, base)
    except Exception:
        return False


def standalone(repo, base):
    """Return whether repo is a self-contained, pristine snapshot checkout."""
    try:
        if not clean(repo, base):
            return False
        repo = _path(repo)
        info = os.lstat(str(repo))
        if not stat.S_ISDIR(info.st_mode):
            return False
        dotgit = repo / ".git"
        info = os.lstat(str(dotgit))
        if not stat.S_ISDIR(info.st_mode):
            return False

        env = _env()
        gitdir = _dir(repo, "--absolute-git-dir", env)
        common = _dir(repo, "--git-common-dir", env)
        if not os.path.samefile(str(gitdir), str(dotgit)):
            return False
        if not os.path.samefile(str(common), str(dotgit)):
            return False

        admin = dotgit / "worktrees"
        if os.path.lexists(str(admin)):
            info = os.lstat(str(admin))
            if not stat.S_ISDIR(info.st_mode) or os.listdir(str(admin)):
                return False

        result = _git(repo, "worktree", "list", "--porcelain", env=env)
        if result.returncode:
            return False
        entries = [
            line[len(b"worktree "):]
            for line in result.stdout.splitlines()
            if line.startswith(b"worktree ")
        ]
        if len(entries) != 1:
            return False
        listed = os.path.realpath(os.fsdecode(entries[0]))
        if listed != os.path.realpath(str(repo)):
            return False

        result = _git(repo, "cat-file", "commit", base, env=env)
        if result.returncode:
            return False
        header, separator, message = result.stdout.partition(b"\n\n")
        if not separator:
            return False
        if any(line.startswith(b"parent ") for line in header.splitlines()):
            return False
        if message.rstrip(b"\n") != b"snapshot":
            return False
        return True
    except Exception:
        return False
