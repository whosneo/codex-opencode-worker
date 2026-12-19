"""Reclaim only proven-clean synchronized worktrees and expired snapshots."""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import retention

WEEK = 7 * 86400


def sweep(parent, worktrees, now=None):
    now = time.time() if now is None else now
    deadline = time.monotonic() + 10
    root = parent.parent
    removed = {"worktrees": 0, "snapshots": 0}
    if parent.resolve() != parent or worktrees.resolve() != worktrees:
        return removed
    pinned = {p.read_text() for p in parent.glob(".*.previous")
              if not p.is_symlink() and p.is_file()}
    jobs, active, latest = [], set(), {}
    for folder in root.iterdir():
        if not re.fullmatch("[a-f0-9]{32}", folder.name) or folder.is_symlink():
            continue
        meta = folder / "meta"
        if not meta.is_file():
            continue
        data = json.loads(meta.read_text())
        repo = Path(data["cwd"])
        result = folder / "result"
        if not result.is_file() or result.stat().st_mtime > now - WEEK:
            if "worktree" not in data or not result.is_file():
                active.add(repo.resolve())
            if "worktree" in data:
                active.add(Path(data["worktree"]).resolve())
            continue
        if repo.parent != parent or not re.fullmatch("snapshot-[a-z0-9_-]+", repo.name):
            continue
        if "worktree" not in data or repo.is_symlink() or not repo.is_dir():
            continue
        wt = worktrees / folder.name / repo.name
        if Path(data["worktree"]) != wt or wt.resolve() != wt:
            continue
        if json.loads(result.read_text()).get("status") == "completed":
            latest[repo] = max(latest.get(repo, 0), result.stat().st_mtime)
            jobs.append((repo, wt, data["base"]))
        else:
            active.add(repo)

    for repo, wt, base in jobs:
        if time.monotonic() >= deadline:
            break
        if not repo.is_dir() or any(
            path in (repo, wt) or repo in path.parents or wt in path.parents
            for path in active
        ):
            continue
        if wt.exists():
            if not (wt / ".git").is_file() or (wt / ".git").is_symlink():
                continue
            if not retention.clean(wt, base):
                import saved
                if not saved.release(root, repo, wt, base, now - WEEK):
                    continue
            proc = subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", str(wt)],
                capture_output=True, timeout=15,
            )
            if proc.returncode:
                continue
            removed["worktrees"] += 1
            try:
                wt.parent.rmdir()
            except OSError:
                pass
        if (repo.name not in pinned and latest[repo] <= now - 4 * WEEK
                and retention.standalone(repo, base)):
            shutil.rmtree(repo)
            removed["snapshots"] += 1
    return removed
