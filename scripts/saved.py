"""Authorize deferred recovery of space only for exact, committed results."""

import fcntl
import hashlib
import json
import re
import subprocess
import uuid
from pathlib import Path

import isolate
import merge
import remote
import retention
import sync_jobs


def digest(data):
    return hashlib.sha256(data).hexdigest()


def confirm(args):
    import preserved

    if set(args) != {"ids", "saved_sha256", "saved_commit"}:
        raise ValueError("Expected only ids, saved_sha256 and saved_commit")
    ids, records, cwd, base = sync_jobs._records(args)
    parts = sync_jobs.exports(ids, records)
    combined = merge.combine_at(merge._root(cwd), base, [p for p in parts if p])
    if not combined or digest(combined) != args["saved_sha256"]:
        raise ValueError("Saved patch changed")
    commit = args["saved_commit"]
    if preserved.prove(cwd, base, combined, commit) is not True:
        raise ValueError("Commit does not preserve these changes")
    marked = []
    for job, source, patch in zip(ids, records, parts):
        if not patch:
            continue
        reply = remote.forward(source["host"], "_saved", {
            "id": job, "digest": digest(patch), "commit": commit,
        })
        if reply != {"marked": job}:
            raise ValueError("Missing preservation acknowledgement")
        marked.append(job)
    return {"marked": marked, "saved_commit": commit}


def mark(args):
    import preserved

    root = sync_jobs.RECEIPTS.parent
    folder = root / sync_jobs.receipt(args["id"]).name
    parent = root / "sources"
    with (parent / ".dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = json.loads((folder / "meta").read_text())
        repo, wt = Path(meta["cwd"]), Path(meta["worktree"])
        if (repo.parent != parent or repo.resolve() != repo
                or wt != Path.home() / ".codex/worktrees" / wt.parent.name / repo.name
                or wt.resolve() != wt or folder.is_symlink()
                or (folder / "successor").exists() or meta.get("peer_review")
                or json.loads((folder / "result").read_text())["status"] != "completed"
                or not merge._SHA.fullmatch(args["commit"])
                or not retention._clean(wt, meta["base"], allow_changes=True)
                or not preserved.matches(repo, wt, meta["base"], args["digest"])):
            raise ValueError("Remote worktree is not eligible")
        owner = root / sync_jobs.receipt(wt.parent.name).name
        if owner.is_symlink():
            raise ValueError("Invalid worktree owner")
        tmp = owner / ("saved." + uuid.uuid4().hex)
        tmp.write_text(json.dumps(args))
        tmp.replace(owner / "saved")
    return {"marked": folder.name}


def release(root, repo, wt, base, cutoff):
    """Called only under the dispatch lock. Never force-remove a worktree."""
    marker = root / wt.parent.name / "saved"
    try:
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_mtime > cutoff:
            return False
        import preserved

        info = json.loads(marker.read_text())
        if not re.fullmatch("[0-9a-f]{32}", info["id"]) or not merge._SHA.fullmatch(info["commit"]):
            return False
        job = root / info["id"]
        meta = json.loads((job / "meta").read_text())
        if (job.is_symlink() or (job / "successor").exists()
                or Path(meta["worktree"]) != wt or Path(meta["cwd"]) != repo
                or meta["base"] != base or not retention.clean(repo, base)
                or not retention._clean(wt, base, allow_changes=True)
                or not preserved.matches(repo, wt, base, info["digest"])):
            return False
        patch = isolate.diff(wt, base)
        if not patch or digest(patch) != info["digest"]:
            return False
        # Undo only the recorded bytes, retaining any other edits. Git rejects
        # conflicting changes; the ordinary clean check remains mandatory.
        for flags in (["--check"], []):
            subprocess.run(
                ["git", "apply", "--reverse", "--binary", "--whitespace=nowarn", *flags, "-"],
                cwd=wt, input=patch, capture_output=True, check=True, timeout=10,
                env=retention._env(),
            )
        return retention.clean(wt, base)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False
