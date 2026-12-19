"""Integrate synced patches in an isolated job and apply after verification."""

import base64
import hashlib
import json
import re
from pathlib import Path

import isolate
import merge
import repair
import sync_jobs
import verify

_SHA256 = re.compile(r"[0-9a-f]{64}")
_JOB = re.compile(r"[0-9a-f]{32}")
_START_KEYS = {"ids", "sha256", "verify", "verify_timeout", "max_repairs"}
_APPLY_KEYS = {"id", "apply_sha256"}

TASK = (
    "请整合并验证当前隔离工作树中已合并的任务补丁。检查所有改动与测试，修复失败用例和问题，"
    "完成一次自审，最后给出简短交付报告（改动、测试结果、遗留风险）。"
    "只处理授权范围内的文件；不要提交、推送、合并、部署或请求额外授权；"
    "遇到权限或信息阻塞时说明并停止。"
)


def _digest(value, label):
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ValueError("Invalid " + label + " sha256")
    return value


def _read(path, label):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, TypeError, ValueError):
        raise ValueError("Invalid integration " + label) from None
    if not isinstance(data, dict):
        raise ValueError("Invalid integration " + label)
    return data


def start(args, local):
    """Re-fetch synced patches, verify the digest and start an isolated job."""
    if not callable(local):
        raise TypeError("local callback must be callable")
    if not isinstance(args, dict):
        raise ValueError("Invalid integration arguments")
    if set(args) - _START_KEYS:
        raise ValueError("Unsupported integration arguments")
    if "sha256" not in args:
        raise ValueError("Integration requires sha256")
    sha256 = _digest(args["sha256"], "integration")
    if "verify" not in args:
        raise ValueError("Integration requires verify")
    command = verify.command(args["verify"])
    extra = {}
    if "verify_timeout" in args:
        extra["verify_timeout"] = verify.timeout(args["verify_timeout"])
    if "max_repairs" in args:
        extra["max_repairs"] = repair.max_repairs(args["max_repairs"])
    if "ids" not in args:
        raise ValueError("Integration requires ids")

    ids, records, cwd, base = sync_jobs._records({"ids": args["ids"]})
    patch = sync_jobs._fetch(ids, records, cwd, base)
    if not patch:
        raise ValueError("Cannot integrate an empty patch")
    digest = hashlib.sha256(patch).hexdigest()
    if digest != sha256:
        raise ValueError("Patch changed; integration digest does not match")
    job = local(
        "delegate",
        dict(
            cwd=cwd,
            task=TASK,
            isolate=True,
            model="flash",
            verify=command,
            _integration={"ids": ids, "sha256": sha256, "base": base},
            _review_patch=base64.b64encode(patch).decode("ascii"),
            **extra,
        ),
    )
    if not isinstance(job, dict):
        raise ValueError("Invalid integration task handle")
    return job


def apply(args, folder):
    """Re-check source and isolated patches, then apply the verified result."""
    if not isinstance(args, dict):
        raise ValueError("Invalid integration apply arguments")
    if set(args) - _APPLY_KEYS or "id" not in args or "apply_sha256" not in args:
        raise ValueError("Integration apply requires only id and apply_sha256")
    if not isinstance(args["id"], str) or not _JOB.fullmatch(args["id"]):
        raise ValueError("Invalid job ID")
    apply_sha = _digest(args["apply_sha256"], "apply")
    try:
        folder = Path(folder)
    except TypeError:
        raise ValueError("Invalid job folder") from None

    meta = _read(folder / "meta", "job metadata")
    result = _read(folder / "result", "job result")
    integration = meta.get("integration")
    if not isinstance(integration, dict):
        raise ValueError("Job has no integration metadata")
    cwd, base, worktree = meta.get("cwd"), meta.get("base"), meta.get("worktree")
    if not all(isinstance(value, str) and value for value in (cwd, base, worktree)):
        raise ValueError("Integration job is missing repository metadata")
    if integration.get("base") != base:
        raise ValueError("Integration baseline does not match job base")
    source_sha = _digest(integration.get("sha256"), "source")
    if "ids" not in integration:
        raise ValueError("Integration job is missing source jobs")
    verification = result.get("verification")
    if (
        result.get("status") != "completed"
        or not isinstance(verification, dict)
        or verification.get("status") != "passed"
    ):
        raise ValueError("Integration task has not passed verification")
    verified_sha = _digest(result.get("verified_sha256"), "verified")
    if verified_sha != apply_sha:
        raise ValueError("Verified patch digest does not match apply_sha256")

    ids, records, rec_cwd, rec_base = sync_jobs._records(
        {"ids": integration["ids"]}
    )
    if rec_cwd != cwd or rec_base != base:
        raise ValueError("Integration repository or baseline changed")
    patch = sync_jobs._fetch(ids, records, rec_cwd, rec_base)
    if not patch:
        raise ValueError("Cannot apply an empty source patch")
    if hashlib.sha256(patch).hexdigest() != source_sha:
        raise ValueError("Source patch changed; integration again")

    final = isolate.diff(worktree, base)
    if not final:
        raise ValueError("Cannot apply an empty integration patch")
    digest = hashlib.sha256(final).hexdigest()
    if digest != verified_sha or digest != apply_sha:
        raise ValueError("Final patch changed; integration again")
    merge.apply(cwd, base, final)
    return dict(
        cwd=cwd,
        base=base,
        sha256=digest,
        bytes=len(final),
        ids=ids,
        applied=True,
    )
