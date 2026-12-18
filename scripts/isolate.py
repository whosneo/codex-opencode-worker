"""Detached Git worktrees and binary diffs without changing the main checkout."""

import os
import subprocess
import tempfile
from pathlib import Path


def _run(cwd, args, env=None):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _git(cwd, *args, env=None):
    result = _run(cwd, args, env=env)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or "git command failed")
    return result.stdout


def create(cwd, path):
    """Create a detached worktree at path from cwd's HEAD and return the base SHA."""
    cwd = Path(cwd)
    if not cwd.is_absolute():
        raise ValueError("cwd must be absolute")
    cwd = cwd.resolve()
    if not cwd.is_dir():
        raise ValueError("cwd must be an existing directory")

    result = _run(cwd, ["rev-parse", "--show-toplevel"])
    if result.returncode:
        raise ValueError("cwd must be a Git repository root")
    top = Path(os.fsdecode(result.stdout.rstrip(b"\r\n"))).resolve()
    if top != cwd:
        raise ValueError("cwd must be a Git repository root")

    result = _run(cwd, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
    if result.returncode:
        raise ValueError("Git repository must have a HEAD commit")
    base = result.stdout.decode("ascii").strip()

    target = Path(path)
    if not target.is_absolute():
        raise ValueError("path must be absolute")
    if os.path.lexists(str(target)):
        raise ValueError("path already exists")

    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    result = _run(
        cwd,
        ["status", "--porcelain=v1", "--untracked-files=no"],
        env=env,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or "git command failed")
    if result.stdout:
        raise ValueError("Tracked files have uncommitted changes")

    _git(cwd, "worktree", "add", "--detach", str(target), base)
    return base


def diff(path, base):
    """Return a binary diff of the worktree against base using a temporary index."""
    path = Path(path)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("path must be an absolute directory")

    with tempfile.TemporaryDirectory(prefix="isolate-index-") as tmp:
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = os.path.join(tmp, "index")
        _git(path, "read-tree", base, env=env)
        _git(path, "add", "-A", env=env)
        return _git(
            path,
            "diff",
            "--cached",
            "--binary",
            "--no-ext-diff",
            "--no-color",
            base,
            "--",
            env=env,
        )
