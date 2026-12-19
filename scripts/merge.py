"""Combine and apply binary Git patches on a temporary index."""

import os
import re
import subprocess
import tempfile
from pathlib import Path

_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _run(cwd, args, env=None, data=None):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _error(result):
    return RuntimeError(
        result.stderr.decode("utf-8", "replace").strip() or "git command failed"
    )


def _git(cwd, *args, env=None, data=None):
    result = _run(cwd, args, env=env, data=data)
    if result.returncode:
        raise _error(result)
    return result.stdout


def _env(**updates):
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.update(updates)
    return env


def _root(cwd):
    path = Path(cwd)
    if not path.is_absolute():
        raise ValueError("cwd must be absolute")
    path = path.resolve()
    if not path.is_dir():
        raise ValueError("cwd must be an existing directory")
    result = _run(path, ["rev-parse", "--show-toplevel"], env=_env())
    if result.returncode:
        raise ValueError("cwd must be a Git repository root")
    top = Path(os.fsdecode(result.stdout.rstrip(b"\r\n"))).resolve()
    if top != path:
        raise ValueError("cwd must be a Git repository root")
    return path


def _check_head(cwd, base):
    if not isinstance(base, str) or not _SHA.fullmatch(base):
        raise ValueError("base must be a full commit SHA")
    result = _run(
        cwd,
        ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        env=_env(),
    )
    if result.returncode:
        raise ValueError("Git repository must have a HEAD commit")
    if result.stdout.decode("ascii").strip() != base:
        raise ValueError("base must match HEAD")


def combine(cwd, base, patches):
    """Combine 1-4 binary diffs against base on a temporary index."""
    cwd = _root(cwd)
    _check_head(cwd, base)
    return combine_at(cwd, base, patches)


def combine_at(cwd, base, patches):
    """Also used to confirm saved results against an earlier base."""
    if not isinstance(base, str) or not _SHA.fullmatch(base):
        raise ValueError("Invalid base")
    if isinstance(patches, (bytes, bytearray, str)):
        raise ValueError("patches must be 1 to 4 bytes objects")
    try:
        patches = list(patches)
    except TypeError:
        raise ValueError("patches must be 1 to 4 bytes objects") from None
    if not 1 <= len(patches) <= 4 or any(not isinstance(p, bytes) for p in patches):
        raise ValueError("patches must be 1 to 4 bytes objects")

    with tempfile.TemporaryDirectory(prefix="merge-index-") as tmp:
        env = _env(GIT_INDEX_FILE=os.path.join(tmp, "index"))
        _git(cwd, "read-tree", base, env=env)
        for patch in patches:
            _git(
                cwd,
                "apply",
                "--cached",
                "--binary",
                "--whitespace=nowarn",
                "-",
                env=env,
                data=patch,
            )
        return _git(
            cwd,
            "diff",
            "--cached",
            "--binary",
            "--no-ext-diff",
            "--no-color",
            base,
            "--",
            env=env,
        )


def apply(cwd, base, patch):
    """Apply a binary diff to a clean worktree whose HEAD is still base."""
    cwd = _root(cwd)
    _check_head(cwd, base)
    if not isinstance(patch, bytes):
        raise ValueError("patch must be bytes")

    env = _env()
    result = _run(cwd, ["status", "--porcelain=v1", "--untracked-files=no"], env=env)
    if result.returncode:
        raise _error(result)
    if result.stdout:
        raise ValueError("Tracked files have uncommitted changes")

    _git(
        cwd,
        "apply",
        "--check",
        "--index",
        "--binary",
        "--whitespace=nowarn",
        "-",
        env=env,
        data=patch,
    )
    _git(
        cwd,
        "apply",
        "--binary",
        "--whitespace=nowarn",
        "-",
        env=env,
        data=patch,
    )
