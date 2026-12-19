"""Join local sync receipts to per-host job reports without sharing local paths."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import remote
import sync_jobs


def projects():
    result = {}
    for path in sync_jobs.RECEIPTS.glob("*"):
        if not re.fullmatch("[0-9a-f]{32}", path.name) or path.is_symlink():
            continue
        try:
            item = json.loads(path.read_text())
            if isinstance(item, dict) and isinstance(item.get("cwd"), str):
                result[path.name] = item
        except (ValueError, OSError):
            continue
    return result


def query(host, args, local):
    args = dict(args)
    project = args.pop("project", None)
    if project is not None:
        if "cwd" in args or not isinstance(project, str) or not Path(project).is_absolute():
            raise ValueError("Use an absolute coordinator project without cwd")
        project = str(Path(project).resolve())
    if host == "all" and "cwd" in args:
        raise ValueError("Use project to filter jobs across hosts")
    receipts = {} if host == "local" else projects()

    def one(target):
        request = dict(args)
        if target == "local":
            if project:
                request["cwd"] = project
            response = local("jobs", request)
        else:
            if project:
                request["_project_ids"] = [
                    job for job, rec in receipts.items()
                    if rec.get("host") == target and rec["cwd"] == project
                ]
            response = remote.forward(target, "jobs", request)
        for row in response["jobs"]:
            row["host"] = target
            rec = receipts.get(row["id"])
            if rec and rec.get("host") == target:
                row.update(project=rec["cwd"], sync=True)
        return response

    if host != "all":
        return one(host)

    def safe(target):
        try:
            return one(target)
        except Exception:
            return {"error": "Host query failed"}

    # Validate filters locally first. Remote failures do not hide other hosts.
    reports = {"local": one("local")}
    hosts = list(dict.fromkeys(remote.hosts()))
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports.update(zip(hosts, pool.map(safe, hosts)))
    return {"hosts": reports}
