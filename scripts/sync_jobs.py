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


def export(folder):
    meta = json.loads((folder / "meta").read_text())
    if json.loads((folder / "result").read_text())["status"] != "completed":
        raise ValueError("Only completed tasks can be gathered")
    patch = isolate.diff(meta["worktree"], meta["base"])
    if len(patch) > LIMIT:
        raise ValueError("Patch exceeds 32 MiB")
    return base64.b64encode(patch).decode("ascii")


def gather(args):
    ids = args["ids"]
    if not isinstance(ids, list) or not 1 <= len(ids) <= 4 or len(set(ids)) != len(ids):
        raise ValueError("Expected 1–4 distinct sync job IDs")
    records = [json.loads(receipt(job).read_text()) for job in ids]
    cwd, base = records[0]["cwd"], records[0]["base"]
    patches = []
    for job, record in zip(ids, records):
        if (record["cwd"], record["base"]) != (cwd, base):
            raise ValueError("Jobs must share one local repository and HEAD")
        data = remote.forward(record["host"], "_export", {"id": job})
        patch = base64.b64decode(data, validate=True)
        if patch:
            patches.append(patch)
    patch = merge.combine(cwd, base, patches) if patches else b""
    digest = hashlib.sha256(patch).hexdigest()
    info = dict(cwd=cwd, base=base, sha256=digest, bytes=len(patch), ids=ids)
    if "apply_sha256" in args:
        if not patch or args["apply_sha256"] != digest:
            raise ValueError("Empty or changed patch; gather again")
        merge.apply(cwd, base, patch)
        return dict(info, applied=True)
    offset = args.get("offset", 0)
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("Invalid offset")
    page = patch[offset:offset + 4000]
    # Avoid splitting UTF-8 characters across pages.
    info["diff"], size = codecs.utf_8_decode(
        page, "replace", offset + len(page) >= len(patch)
    )
    if offset + size < len(patch):
        info["next"] = offset + size
    return info
