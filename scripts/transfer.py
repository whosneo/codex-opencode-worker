"""Transfer a clean Git HEAD as a self-contained pack without history."""

import base64
import binascii
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

MAX_PACK = 32 * 1024 * 1024
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _env(**extra):
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.update(extra)
    return env


def _run(cwd, args, input=None, env=None):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        input=input,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _git(cwd, *args, input=None, env=None):
    result = _run(cwd, args, input=input, env=env)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or "git command failed")
    return result.stdout


def _reject_submodules(repo, tree):
    output = _git(repo, "ls-tree", "-r", "-z", tree, env=_env())
    for entry in output.split(b"\0"):
        if not entry:
            continue
        meta = entry.split(b"\t", 1)[0]
        mode, kind, _sha = meta.split(b" ", 2)
        if mode == b"160000" or kind == b"commit":
            raise ValueError("Submodules are not supported")


_DEFAULT_LIMIT = object()


def _pack(cwd, tree, exclude=None, limit=_DEFAULT_LIMIT):
    if limit is _DEFAULT_LIMIT:
        limit = MAX_PACK
    revs = tree + "\n"
    if exclude is not None:
        revs += "^" + exclude + "\n"
    with subprocess.Popen(
        ["git", "pack-objects", "--stdout", "--revs", "--no-reuse-delta"],
        cwd=str(cwd),
        env=_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        proc.stdin.write(revs.encode("ascii"))
        proc.stdin.close()
        if limit is None:
            data = proc.stdout.read()
        else:
            data = proc.stdout.read(limit + 1)
            if len(data) > limit:
                proc.kill()
                raise ValueError("Git pack exceeds 32 MiB")
        if proc.wait():
            raise RuntimeError("git pack-objects failed")
        return data


def snapshot(cwd, previous=None):
    """Return a JSON-ready snapshot of a clean Git root's HEAD tree."""
    cwd = Path(cwd)
    if not cwd.is_absolute():
        raise ValueError("cwd must be absolute")
    cwd = cwd.resolve()
    if not cwd.is_dir():
        raise ValueError("cwd must be an existing directory")

    result = _run(cwd, ["rev-parse", "--show-toplevel"], env=_env())
    if result.returncode:
        raise ValueError("cwd must be a Git repository root")
    top = Path(os.fsdecode(result.stdout.rstrip(b"\r\n"))).resolve()
    if top != cwd:
        raise ValueError("cwd must be a Git repository root")

    result = _run(
        cwd,
        ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        env=_env(),
    )
    if result.returncode:
        raise ValueError("Git repository must have a HEAD commit")
    base = result.stdout.decode("ascii").strip()
    tree = _git(cwd, "rev-parse", "--verify", base + "^{tree}", env=_env())
    tree = tree.decode("ascii").strip()

    _reject_submodules(cwd, tree)

    result = _run(
        cwd,
        ["status", "--porcelain=v1", "--untracked-files=no"],
        env=_env(),
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or "git command failed")
    if result.stdout:
        raise ValueError("Tracked files have uncommitted changes")

    incremental = None
    if (
        isinstance(previous, str)
        and len(previous) == len(tree)
        and _SHA.fullmatch(previous)
    ):
        result = _run(cwd, ["cat-file", "-t", previous], env=_env())
        if not result.returncode and result.stdout.strip() == b"tree":
            incremental = previous

    pack = _pack(cwd, tree, incremental)
    data = {
        "base": base,
        "tree": tree,
        "pack": base64.b64encode(pack).decode("ascii"),
    }
    if incremental is not None:
        data["previous"] = incremental
    return data


def _parse(data):
    if isinstance(data, (str, bytes, bytearray)):
        try:
            data = json.loads(data)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("snapshot must be JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("snapshot must be a dict")
    try:
        base, tree, encoded = data["base"], data["tree"], data["pack"]
    except KeyError as exc:
        raise ValueError("snapshot is missing fields") from exc
    if not all(isinstance(value, str) for value in (base, tree, encoded)):
        raise ValueError("snapshot fields must be strings")
    if not _SHA.fullmatch(base) or not _SHA.fullmatch(tree):
        raise ValueError("snapshot hashes are invalid")
    if len(encoded) > 4 * ((MAX_PACK + 2) // 3):
        raise ValueError("Git pack exceeds 32 MiB")
    try:
        pack = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("snapshot pack is not valid base64") from exc
    if not pack or len(pack) > MAX_PACK:
        raise ValueError("Git pack is empty or exceeds 32 MiB")
    previous = None
    if "previous" in data:
        previous = data["previous"]
        if (
            not isinstance(previous, str)
            or len(previous) != len(tree)
            or not _SHA.fullmatch(previous)
        ):
            raise ValueError("snapshot hashes are invalid")
    return tree, pack, previous


def restore(data, parent, prior=None):
    """Restore snapshot data into a new independent repository under parent."""
    tree, pack, previous = _parse(data)
    parent = Path(os.path.abspath(os.fspath(parent)))
    if not parent.is_dir():
        raise ValueError("parent must be an existing directory")

    old_pack = None
    if previous is not None:
        if prior is None:
            raise ValueError("Incremental snapshot requires a prior repository")
        prior = Path(os.path.abspath(os.fspath(prior)))
        if not prior.is_dir():
            raise ValueError("prior must be an existing directory")
        result = _run(prior, ["rev-parse", "--show-toplevel"], env=_env())
        if result.returncode:
            raise ValueError("prior must be a Git repository root")
        top = Path(os.fsdecode(result.stdout.rstrip(b"\r\n"))).resolve()
        if top != prior.resolve():
            raise ValueError("prior must be a Git repository root")
        result = _run(
            prior,
            ["rev-parse", "--verify", "--quiet", "HEAD^{tree}"],
            env=_env(),
        )
        if result.returncode:
            raise ValueError("prior repository must have a HEAD tree")
        prior_tree = result.stdout.decode("ascii", "replace").strip()
        if prior_tree != previous:
            raise ValueError("prior HEAD tree does not match snapshot")
        old_pack = _pack(prior, previous, limit=None)

    repo = Path(tempfile.mkdtemp(prefix="snapshot-", dir=str(parent)))
    try:
        fmt = "sha256" if len(tree) == 64 else "sha1"
        _git(repo, "init", "-q", "--object-format=" + fmt, env=_env())
        if old_pack is not None:
            try:
                _git(repo, "unpack-objects", "-q", input=old_pack, env=_env())
            except RuntimeError as exc:
                raise ValueError("prior tree pack is invalid") from exc
        try:
            _git(repo, "unpack-objects", "-q", input=pack, env=_env())
        except RuntimeError as exc:
            raise ValueError("snapshot pack is invalid") from exc

        try:
            kind = _git(repo, "cat-file", "-t", tree, env=_env())
            if kind.strip() != b"tree":
                raise ValueError("snapshot tree is invalid")
            _reject_submodules(repo, tree)
        except RuntimeError as exc:
            raise ValueError("snapshot tree is invalid") from exc

        commit_env = _env(
            GIT_AUTHOR_NAME="snapshot",
            GIT_AUTHOR_EMAIL="snapshot@invalid",
            GIT_COMMITTER_NAME="snapshot",
            GIT_COMMITTER_EMAIL="snapshot@invalid",
        )
        commit = _git(
            repo,
            "-c",
            "commit.gpgsign=false",
            "commit-tree",
            tree,
            input=b"snapshot\n",
            env=commit_env,
        )
        commit = commit.decode("ascii").strip()
        try:
            _git(
                repo,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.autocrlf=false",
                "checkout",
                "-q",
                "--detach",
                commit,
                env=commit_env,
            )
        except RuntimeError as exc:
            raise ValueError("snapshot cannot be checked out") from exc

        restored_tree = _git(repo, "rev-parse", "HEAD^{tree}", env=_env())
        if restored_tree.decode("ascii").strip() != tree:
            raise ValueError("snapshot tree verification failed")
        if previous is not None:
            # Drop obsolete loose blobs in this newly created private repo only.
            _git(repo, "prune", "--expire=now", env=_env())
        return repo
    except BaseException:
        shutil.rmtree(str(repo), ignore_errors=True)
        raise
