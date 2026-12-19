"""Read-only checks for reclaiming preserved commits and isolated worktrees."""

import hashlib
import hmac
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

import isolate

_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DIGEST = re.compile(r"[0-9a-f]{64}")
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


def _env(**extra):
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
    env.update(extra)
    return env


def _run(cwd, args, env, data=None):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _git(cwd, args, env, data=None):
    result = _run(cwd, args, env, data)
    if result.returncode:
        raise ValueError("git command failed")
    return result.stdout


def _commit(cwd, value, env):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("expected a full commit SHA")
    result = _run(
        cwd, ["rev-parse", "--verify", "--quiet", value + "^{commit}"], env
    )
    if result.returncode or result.stdout.strip() != value.encode("ascii"):
        raise ValueError("commit is unavailable")
    return value


def _root(cwd):
    if not isinstance(cwd, (str, os.PathLike)):
        raise ValueError("cwd must be a Git repository root")
    path = Path(cwd)
    if not path.is_absolute():
        raise ValueError("cwd must be absolute")
    path = path.resolve()
    if not path.is_dir():
        raise ValueError("cwd must be an existing directory")
    result = _run(
        path, ["rev-parse", "--show-toplevel"], _env()
    )
    if result.returncode:
        raise ValueError("cwd must be a Git repository root")
    top = os.path.realpath(os.fsdecode(result.stdout.rstrip(b"\r\n")))
    if top != os.path.realpath(str(path)):
        raise ValueError("cwd must be a Git repository root")
    return path


def prove(cwd, base, patch, commit):
    """Prove that applying patch on base reproduces commit's exact tree."""
    root = _root(cwd)
    if not isinstance(patch, bytes):
        raise ValueError("patch must be bytes")
    env = _env()
    base = _commit(root, base, env)
    commit = _commit(root, commit, env)
    if _run(root, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], env).returncode:
        raise ValueError("Git repository must have a HEAD commit")
    if _run(root, ["merge-base", "--is-ancestor", commit, "HEAD"], env).returncode:
        raise ValueError("commit is not in current HEAD history")
    if _run(root, ["merge-base", "--is-ancestor", base, commit], env).returncode:
        raise ValueError("base is not an ancestor of commit")

    with tempfile.TemporaryDirectory(prefix="preserved-index-") as tmp:
        tenv = _env(GIT_INDEX_FILE=os.path.join(tmp, "index"))
        _git(root, ["read-tree", base], tenv)
        _git(
            root,
            ["apply", "--cached", "--binary", "--whitespace=nowarn", "-"],
            tenv,
            data=patch,
        )
        tree = _git(root, ["write-tree"], tenv).decode("ascii", "replace").strip()
        expected = (
            _git(root, ["rev-parse", "--verify", commit + "^{tree}"], env)
            .decode("ascii", "replace")
            .strip()
        )
    if tree != expected:
        raise ValueError("patch tree does not match commit")
    return True


def _path(value):
    if not isinstance(value, (str, os.PathLike)):
        return None
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        return None
    try:
        if not stat.S_ISDIR(os.lstat(str(path)).st_mode):
            return None
        if path.resolve(strict=True) != path:
            return None
    except (OSError, ValueError):
        return None
    return path


def _git_dir(path, option, env):
    result = _run(path, ["rev-parse", option], env)
    if result.returncode:
        return None
    raw = os.fsdecode(result.stdout.rstrip(b"\r\n"))
    target = Path(raw)
    if not target.is_absolute():
        target = path / target
    return os.path.realpath(str(target))


def _has_nested_repo(root):
    def fail(error):
        raise error

    for current, dirs, files in os.walk(
        str(root), topdown=True, followlinks=False, onerror=fail
    ):
        if Path(current) == root:
            continue
        if ".git" in dirs or ".git" in files:
            return True
    return False


def _worktree_clean(wt, gitdir, env):
    if any(os.path.lexists(os.path.join(gitdir, name)) for name in _MARKERS):
        return False
    if any(name.endswith(".lock") for name in os.listdir(gitdir)):
        return False
    result = _run(
        wt,
        [
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignored",
            "--ignore-submodules=none",
        ],
        env,
    )
    if result.returncode:
        return False
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        code = record[:2]
        if code == b"??":
            if record[3:].endswith(b"/"):
                return False
            continue
        if code == b"!!":
            return False
        if len(code) != 2 or code[0:1] != b" ":
            return False
        if code[1:2] not in (b" ", b"M", b"D", b"T"):
            return False

    result = _run(wt, ["ls-files", "--stage", "-z"], env)
    if result.returncode:
        return False
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        meta, sep, _name = entry.partition(b"\t")
        parts = meta.split()
        if not sep or len(parts) != 3:
            return False
        mode, _sha, stage = parts
        if mode == b"160000" or stage != b"0":
            return False

    result = _run(wt, ["ls-tree", "-r", "-z", "HEAD"], env)
    if result.returncode:
        return False
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        meta, sep, _name = entry.partition(b"\t")
        parts = meta.split()
        if not sep or len(parts) != 3:
            return False
        mode, kind, _sha = parts
        if mode == b"160000" or kind == b"commit":
            return False
    return not _has_nested_repo(wt)


def matches(repo, wt, base, digest):
    """Return whether wt is the clean isolated worktree for repo, base and digest."""
    try:
        if not isinstance(base, str) or not _SHA.fullmatch(base):
            return False
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            return False
        repo = _path(repo)
        wt = _path(wt)
        if repo is None or wt is None or repo == wt:
            return False
        env = _env()
        if _git_dir(repo, "--show-toplevel", env) != str(repo):
            return False
        repo_common = _git_dir(repo, "--git-common-dir", env)
        if repo_common is None:
            return False
        if _run(
            repo, ["rev-parse", "--verify", "--quiet", base + "^{commit}"], env
        ).stdout.strip() != base.encode("ascii"):
            return False

        dotgit = wt / ".git"
        try:
            if not stat.S_ISREG(os.lstat(str(dotgit)).st_mode):
                return False
        except OSError:
            return False
        if _git_dir(wt, "--show-toplevel", env) != str(wt):
            return False
        if _git_dir(wt, "--git-common-dir", env) != repo_common:
            return False
        wt_gitdir = _git_dir(wt, "--absolute-git-dir", env)
        if wt_gitdir is None or os.path.dirname(wt_gitdir) != os.path.join(
            repo_common, "worktrees"
        ):
            return False

        listed = _run(repo, ["worktree", "list", "--porcelain"], env)
        if listed.returncode:
            return False
        entries = [
            os.path.realpath(os.fsdecode(line[len(b"worktree "):]))
            for line in listed.stdout.splitlines()
            if line.startswith(b"worktree ")
        ]
        if str(wt) not in entries:
            return False

        symbolic = _run(wt, ["symbolic-ref", "-q", "HEAD"], env)
        if symbolic.returncode != 1 or symbolic.stdout:
            return False
        head = _run(wt, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], env)
        if head.returncode or head.stdout.strip() != base.encode("ascii"):
            return False
        if not _worktree_clean(wt, wt_gitdir, env):
            return False

        patch = isolate.diff(wt, base)
        if not patch:
            return False
        return hmac.compare_digest(hashlib.sha256(patch).hexdigest(), digest)
    except Exception:
        return False
