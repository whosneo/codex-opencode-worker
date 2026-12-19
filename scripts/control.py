"""Host dispatch and isolated change review."""

import codecs
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import batch
import collect as collector
import isolate
import remote
import sync_jobs


def configure():
    path = Path.home() / ".config/opencode-worker/settings.json"
    if path.is_file():
        config = json.loads(path.read_text())
        for key in ("hosts", "node"):
            if key in config:
                os.environ.setdefault("OPENCODE_WORKER_" + key.upper(), config[key])


def rpc(name, args, local):
    args = dict(args)
    host = args.pop("host", "local")
    if name.startswith("_") or any(k.startswith("_") for k in args):
        raise ValueError("Internal RPC only")
    if name == "jobs":
        import dashboard
        return dashboard.query(host, args, local)
    if name == "integrate":
        if host != "local":
            raise ValueError("Integration requires the coordinator")
        if "id" in args or "apply_sha256" in args:
            if set(args) != {"id", "apply_sha256"}:
                raise ValueError("Apply requires only id and apply_sha256")
        elif not {"ids", "sha256", "verify"} <= args.keys() or set(args) - {
            "ids", "sha256", "verify", "verify_timeout", "max_repairs"
        }:
            raise ValueError("Expected ids, sha256 and verify for integration")
        return local(name, args)
    if name == "gather":
        if "saved_commit" in args or "saved_sha256" in args:
            import saved
            return saved.confirm(args)
        if "reviewer" in args:
            import peer
            if set(args) != {"ids", "reviewer", "review_sha256"}:
                raise ValueError("Review requires only ids, reviewer and review_sha256")
            return peer.submit(args["ids"], args["reviewer"], args["review_sha256"], local)
        if "review_sha256" in args:
            raise ValueError("Missing reviewer")
        return sync_jobs.gather(args)
    if name == "delegate":
        sync = args.pop("sync", False)
        if not isinstance(sync, bool):
            raise ValueError("sync must be boolean")
        if "resume" in args and not sync:
            if host != "local" or "cwd" not in args or not callable(local):
                raise ValueError("Use sync for remote resumption")
            return resume_local(args, local)
        if sync:
            return sync_jobs.submit(host, args)
    if name == "hosts":
        return ["local", *remote.hosts()]
    if name == "parallel":
        return batch.dispatch(args["tasks"], lambda item: rpc("delegate", item, local))
    if name == "collect":
        return collector.run(
            args,
            lambda item, wait: rpc(
                "result",
                {"id": item["id"], "host": item["host"], "wait": wait},
                local,
            ),
            default_host=host,
        )
    if host != "local":
        data = remote.forward(host, name, args)
    else:
        data = local(name, args)
    if name == "delegate":
        data["host"] = host
    return data


def resume_local(args, local):
    prior = args.pop("resume")
    folder = sync_jobs.RECEIPTS.parent / sync_jobs.receipt(prior).name
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("Unknown job")
    # Lock metadata, not the directory mtime used to detect an interruption.
    with (folder / "meta").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = json.load(lock)
        if Path(meta["cwd"]).parent == folder.parent / "sources":
            raise ValueError("Use sync to resume a synchronized task")
        marker = folder / "successor"
        if marker.exists():
            raise ValueError("Use the successor job")
        job = local("delegate", dict(args, _resume_job=prior, isolate=False))
        marker.write_text(job["id"])
        return dict(job, host="local")


def single(local):
    import sys

    try:
        request = json.load(sys.stdin)
        if "host" in request["args"] or request["name"] in (
            "parallel",
            "hosts",
            "collect",
            "integrate",
        ):
            raise ValueError("Nested forwarding disabled")
        if request["name"] == "jobs" and {"cwd", "_project_ids"} <= request["args"].keys():
            raise ValueError("Ambiguous job query")
        if request["name"] == "_saved":
            import saved
            data = saved.mark(request["args"])
        elif request["name"] == "_sync":
            data = sync_jobs.start(request["args"], local)
        else:
            data = local(request["name"], request["args"])
        response = {"data": data}
    except Exception as exc:  # noqa: BLE001
        response = {"error": str(exc)[:240]}
    print(json.dumps(response))


def sdk_args(model, args):
    node = os.environ.get("OPENCODE_WORKER_NODE") or shutil.which("node")
    script = Path(__file__).resolve().with_name("sdk.mjs")
    if (
        not node
        or not (script.parent.parent / "node_modules/@opencode/client").is_dir()
    ):
        raise ValueError(
            "SDK unavailable: install Node and run npm ci --ignore-scripts"
        )
    return [node, str(script), model, args.get("session", ""), args["task"]]


def checkout(folder, cwd):
    path = Path.home() / ".codex" / "worktrees" / folder.name / cwd.name
    path.parent.mkdir(parents=True, exist_ok=False)
    base = isolate.create(cwd, path)
    return {"worktree": str(path), "base": base}


def review(folder, args):
    meta = json.loads((folder / "meta").read_text())
    if (folder / "successor").exists():
        raise ValueError("Review the successor job")
    if meta.get("integration") and "apply_sha256" in args:
        raise ValueError("Use integrate to apply verified changes")
    if meta.get("peer_review") and "apply_sha256" in args:
        raise ValueError("Review copies cannot be applied")
    if "worktree" not in meta or not (folder / "result").is_file():
        raise ValueError("Requires a finished isolated job")
    path = Path(meta["worktree"])
    base = meta["base"]
    patch = isolate.diff(path, base)
    digest = hashlib.sha256(patch).hexdigest()
    info = {"base": base, "worktree": str(path), "sha256": digest, "bytes": len(patch)}
    if "apply_sha256" not in args:
        offset = args.get("offset", 0)
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("Invalid offset")
        page = patch[offset : offset + 4000]
        info["diff"], size = codecs.utf_8_decode(
            page, "replace", offset + len(page) >= len(patch)
        )
        if offset + size < len(patch):
            info["next"] = offset + size
        return info
    if args["apply_sha256"] != digest or not patch:
        raise ValueError("Patch empty or changed; review again")
    repo = meta["cwd"]

    def git(*cmd, data=None):
        return subprocess.run(
            ["git", "-C", repo, *cmd], input=data, check=True, capture_output=True
        ).stdout

    if git("rev-parse", "HEAD").decode().strip() != base or git(
        "status", "--porcelain", "--untracked-files=no"
    ):
        raise ValueError("Original HEAD changed or tracked changes present")
    git("apply", "--check", "-", data=patch)
    git("apply", "-", data=patch)
    return dict(info, applied=True)
