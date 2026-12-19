"""Ship HEAD trees to trusted workers and gather their changes locally."""

import base64
import codecs
import fcntl
import subprocess
import hashlib
import json
import re
import os
import uuid
import time
from pathlib import Path

import patch_cache
import patch_view
import housekeeping
import reuse
import isolate
import merge
import remote
import transfer
import source_cache

RECEIPTS = Path.home() / ".local/state/opencode-worker-v2/receipts"
LIMIT = 32 * 1024 * 1024


def receipt(job):
    if not isinstance(job, str) or not re.fullmatch("[0-9a-f]{32}", job):
        raise ValueError("Invalid sync job ID")
    return RECEIPTS / job


def submit(host, args):
    if host not in remote.hosts():
        raise ValueError("Sync requires an allowed SSH host")
    if "session" in args or "retry" in args:
        raise ValueError("Sync requires a fresh task")
    cwd = args.pop("cwd")
    path = str(Path(cwd).resolve())
    if "resume" in args:
        prior = args.pop("resume")
        record = json.loads(receipt(prior).read_text())
        if record["host"] != host or record["cwd"] != path:
            raise ValueError("Resume requires the original host and repository")
        merge._check_head(merge._root(cwd), record["base"])
        if merge._git(path, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError("Tracked changes present")
        job = remote.forward(host, "_sync", {"resume": prior, "task": args})
        with receipt(job["id"]).open("x") as stream:
            json.dump(record, stream)
        return dict(job, host=host, source_base=record["base"], sync_mode="resume", pack_bytes=0)
    key = hashlib.sha256(os.fsencode(path)).hexdigest()
    RECEIPTS.mkdir(mode=0o700, parents=True, exist_ok=True)
    hint = RECEIPTS / f"{host}-{key}"
    previous = hint.read_text().strip() if hint.is_file() else None
    source = transfer.snapshot(cwd, previous=previous)

    def send(snapshot):
        return remote.forward(host, "_sync", dict(source=snapshot, task=args, key=key))

    job = send(source)
    sent = len(base64.b64decode(source["pack"]))
    mode = "incremental" if source.get("previous") else "full"
    # Only a pre-dispatch cache miss permits replay. Never retry SSH errors.
    if mode == "incremental" and job == {"cache_miss": True}:
        full = transfer.snapshot(cwd)
        if full["base"] != source["base"]:
            raise ValueError("HEAD changed during synchronization")
        sent += len(base64.b64decode(full["pack"]))
        mode = "fallback"
        job = send(full)
    record = dict(host=host, cwd=path, base=source["base"])
    with receipt(job["id"]).open("x") as stream:
        json.dump(record, stream)
    try:
        tmp = hint.with_suffix("." + uuid.uuid4().hex)
        tmp.write_text(source["tree"])
        tmp.replace(hint)
    except OSError:
        pass  # A missing hint only costs a full transfer next time.
    return dict(job, host=host, source_base=source["base"], sync_mode=mode, pack_bytes=sent)


def start(args, local):
    parent = Path.home() / ".local/state/opencode-worker-v2/sources"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Serialize pointer updates, checkout registration and reclamation.
    with (parent / ".dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if "resume" in args:
            folder = parent.parent / receipt(args["resume"]).name
            meta = json.loads((folder / "meta").read_text())
            repo = Path(meta["cwd"])
            if repo.parent != parent or not repo.name.startswith("snapshot-") or repo.resolve() != repo:
                raise ValueError("Expected a synchronized snapshot")
            marker = folder / "successor"
            if marker.exists():
                raise ValueError("Use successor job " + marker.read_text())
            task = dict(args["task"], cwd=str(repo), isolate=False, _resume_job=folder.name)
            job = local("delegate", task)
            marker.write_text(job["id"])
            return job
        return _start(args, local, parent)


def _start(args, local, parent):
    source, key = args["source"], args.get("key")
    prior = source_cache.previous(parent, key) if key else None
    reused = prior is not None and reuse.reusable(prior, source["tree"])
    if reused:
        repo = prior
    elif source.get("previous"):
        try:
            if prior is None:
                return {"cache_miss": True}
            repo = transfer.restore(source, parent, prior=prior)
        except (OSError, RuntimeError, ValueError):
            return {"cache_miss": True}
    else:
        repo = transfer.restore(source, parent)
    if key and not reused:
        source_cache.remember(parent, key, repo)
    cleaned = None
    try:
        stamp = parent / ".last-sweep"
        if not stamp.exists() or time.time() - stamp.stat().st_mtime >= 86400:
            cleaned = housekeeping.sweep(parent, Path.home() / ".codex/worktrees")
            stamp.touch()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
        cleaned = {"skipped": True}
    job = local("delegate", dict(args["task"], cwd=str(repo), isolate=True))
    return dict(job, snapshot_reused=reused, cleanup=cleaned)


def export(folder, evidence=False):
    with (folder.parent / "sources" / ".dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        marker = folder / "successor"
        if marker.exists():
            raise ValueError("Use successor job " + marker.read_text())
        encoded = _export(folder)
        if not evidence:
            return encoded
        result = json.loads((folder / "result").read_text())
        verification = result.get("verification") or {}
        return {"patch": encoded, "verified": verification.get("status") == "passed"}


def _export(folder):
    meta = json.loads((folder / "meta").read_text())
    if json.loads((folder / "result").read_text())["status"] != "completed":
        raise ValueError("Only completed tasks can be gathered")
    patch = isolate.diff(meta["worktree"], meta["base"])
    if len(patch) > LIMIT:
        raise ValueError("Patch exceeds 32 MiB")
    return base64.b64encode(patch).decode("ascii")


CACHE = None


def _cache_root():
    return RECEIPTS / ".gather-cache" if CACHE is None else CACHE


def _records(args):
    ids = args["ids"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 4
        or any(not isinstance(job, str) for job in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("Expected 1–4 distinct sync job IDs")
    records = [json.loads(receipt(job).read_text()) for job in ids]
    cwd, base = records[0]["cwd"], records[0]["base"]
    for record in records:
        if (record["cwd"], record["base"]) != (cwd, base):
            raise ValueError("Jobs must share one local repository and HEAD")
    return ids, records, cwd, base


def _mode(args):
    if "mode" not in args:
        mode = "apply" if "apply_sha256" in args else "diff"
    else:
        mode = args["mode"]
        if mode not in ("summary", "files", "diff", "apply"):
            raise ValueError("Invalid gather mode")
    if mode == "apply":
        if "apply_sha256" not in args:
            raise ValueError("apply mode requires apply_sha256")
    elif "apply_sha256" in args:
        raise ValueError("apply_sha256 requires apply mode")
    return mode, args.get("apply_sha256")


def _fetch(ids, records, cwd, base, verification=None):
    parts = exports(ids, records, verification)
    patches = [p for p in parts if p]
    patch = merge.combine(cwd, base, patches) if patches else b""
    if len(patch) > LIMIT:
        raise ValueError("Patch exceeds 32 MiB")
    return patch


def exports(ids, records, verification=None):
    patches = []
    for job, record in zip(ids, records):
        request = {"id": job}
        if verification is not None:
            request["evidence"] = True
        data = remote.forward(record["host"], "_export", request)
        if verification is not None:
            verification[job] = isinstance(data, dict) and data.get("verified") is True
            if isinstance(data, dict):
                data = data["patch"]
        if not isinstance(data, str) or len(data) > 4 * ((LIMIT + 2) // 3):
            raise ValueError("Invalid patch export")
        patch = base64.b64decode(data, validate=True)
        patches.append(patch)
    return patches


def _resolve(args, ids, records, cwd, base, verification=None):
    scope = dict(cwd=cwd, base=base, ids=ids)
    if "cache_sha256" in args:
        token = args["cache_sha256"]
        if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
            raise ValueError("Invalid cache_sha256")
        patch = patch_cache.load(_cache_root(), token, scope)
        if patch is None:
            raise ValueError("Cached patch expired or unavailable; gather again")
        return patch, token
    patch = _fetch(ids, records, cwd, base, verification)
    token = patch_cache.store(_cache_root(), scope, patch)
    return patch, token


def full_patch(args):
    """Return the complete merged patch bytes for gather arguments."""
    mode, _ = _mode(args)
    ids, records, cwd, base = _records(args)
    if mode == "apply":
        return _fetch(ids, records, cwd, base)
    patch, _ = _resolve(args, ids, records, cwd, base)
    return patch


def gather(args):
    mode, apply_sha = _mode(args)
    files = patch_view.check_files(args["files"]) if "files" in args else None
    hunks = None
    if "hunks" in args:
        patch_view.check_hunks(args["hunks"])
        hunks = args["hunks"]
    if mode == "apply" and (files is not None or hunks is not None):
        raise ValueError("Apply mode does not accept filters")
    if hunks is not None and mode != "diff":
        raise ValueError("hunks requires diff mode")
    ids, records, cwd, base = _records(args)
    if mode == "apply":
        patch = _fetch(ids, records, cwd, base)
        digest = hashlib.sha256(patch).hexdigest()
        info = dict(cwd=cwd, base=base, sha256=digest, bytes=len(patch), ids=ids)
        if not patch or apply_sha != digest:
            raise ValueError("Empty or changed patch; gather again")
        merge.apply(cwd, base, patch)
        return dict(info, applied=True)
    if "offset" in args and mode != "diff":
        raise ValueError("offset requires diff mode")
    verification = {} if mode == "summary" else None
    patch, token = _resolve(args, ids, records, cwd, base, verification)
    digest = hashlib.sha256(patch).hexdigest()
    info = dict(
        cwd=cwd,
        base=base,
        sha256=digest,
        bytes=len(patch),
        ids=ids,
        cache_sha256=token,
    )
    if mode == "summary":
        changes = patch_view.parse(patch)
        info.update(patch_view.summary(changes, files))
        info["paths"] = [item.path for item in patch_view.select(changes, files)]
        if verification:
            info["verified"] = verification
        return info
    if mode == "files":
        changes = patch_view.parse(patch)
        info["files"] = patch_view.details(changes, files)
        info["risks"] = patch_view.risks(changes, files)
        return info
    offset = args.get("offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("Invalid offset")
    filtered = patch_view.render(patch, files, hunks)
    page = filtered[offset:offset + 4000]
    # Avoid splitting UTF-8 characters across pages.
    info["diff"], size = codecs.utf_8_decode(
        page, "replace", offset + len(page) >= len(filtered)
    )
    if offset + size < len(filtered):
        info["next"] = offset + size
    return info
