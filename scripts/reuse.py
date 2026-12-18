"""Reuse checks for existing snapshot repositories."""

import os
import re
import stat
import subprocess
from pathlib import Path

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _env():
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run(repo, args, env):
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def reusable(repo, tree):
    """Return True when repo is an intact detached snapshot of tree."""
    try:
        if not isinstance(tree, str) or not _SHA.fullmatch(tree):
            return False
        if not isinstance(repo, (str, os.PathLike)):
            return False
        path = Path(repo)
        if not path.is_absolute():
            return False
        if not stat.S_ISDIR(os.lstat(str(path)).st_mode):
            return False
        if not stat.S_ISDIR(os.lstat(str(path / ".git")).st_mode):
            return False
        env = _env()

        def git(*args):
            result = _run(path, args, env)
            if result.returncode:
                raise RuntimeError("git command failed")
            return os.fsdecode(result.stdout.rstrip(b"\r\n"))

        if os.path.realpath(git("rev-parse", "--show-toplevel")) != os.path.realpath(
            str(path)
        ):
            return False
        gitdir = os.path.realpath(str(path / ".git"))
        if os.path.realpath(git("rev-parse", "--absolute-git-dir")) != gitdir:
            return False
        common = git("rev-parse", "--git-common-dir")
        if os.path.realpath(os.path.join(str(path), common)) != gitdir:
            return False
        if _run(path, ["symbolic-ref", "-q", "HEAD"], env).returncode != 1:
            return False
        head = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        if not _SHA.fullmatch(head):
            return False
        if git("rev-parse", "--verify", "--quiet", "HEAD") != head:
            return False
        if git("rev-list", "--parents", "-n", "1", "HEAD").split() != [head]:
            return False
        if git("rev-parse", "--verify", "--quiet", "HEAD^{tree}") != tree:
            return False
        result = _run(
            path,
            ["status", "--porcelain=v1", "--untracked-files=all", "--ignored"],
            env,
        )
        if result.returncode or result.stdout:
            return False
        result = _run(path, ["fsck", "--connectivity-only"], env)
        return result.returncode == 0
    except Exception:
        return False
