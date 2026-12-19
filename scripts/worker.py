"""Local stdio MCP adapter for OpenCode 2. Python 3.9+, no dependencies."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import control
import archive
import isolate
import repair
import verify
from lifecycle import INTERRUPTED_AFTER, execute
from policy import route, usage
from summary import summarize

os.umask(0o077)
ROOT = Path.home() / ".local/state/opencode-worker-v2"
_POPEN = subprocess.Popen

BIN = (
    "/Applications/OpenCode.app/Contents/Resources/opencode-cli"
    if sys.platform == "darwin"
    else str(Path.home() / ".opencode/bin/opencode")
)
MODELS = {
    "flash": "opencode-go/deepseek-v4.1-flash",
    "pro": "opencode-go/deepseek-v4-pro",
}
STR = {"type": "string"}
TOOLS = [
    (
        "delegate",
        "Start an OpenCode Go task on the chosen host. Return job ID. Use only for authorized project work. Optional delivery mode, verify command and session resume.",
        {
            "cwd": STR,
            "task": STR,
            "model": {"type": "string", "enum": ["auto", *MODELS]},
            "session": STR,
            "retry": {
                "type": "string",
                "description": "Previous failed job ID in this directory. Send a fresh corrective task after inspecting changes.",
            },
            "delivery": {
                "type": "boolean",
                "description": "Ask the model to implement, test, fix, self-review and report briefly",
            },
            "verify": {
                "type": "array",
                "items": STR,
                "minItems": 1,
                "maxItems": 64,
                "description": "Caller-authorized argv run without a shell after model completion",
            },
            "verify_timeout": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": 600,
                "description": "Verification timeout in seconds (default 120)",
            },
            "max_repairs": {
                "type": "integer",
                "minimum": 0,
                "maximum": 2,
                "description": "Automatically resume the same session to fix a failed verification, up to 2 rounds (default 0); requires verify",
            },
            "resume": {
                "type": "string",
                "description": "Local isolated or synchronized job ID to continue with a new task. For sync, use the original host, cwd and sync=true.",
            },
        },
        ["cwd", "task"],
    ),
    (
        "result",
        "Wait up to 25 seconds for compact results including session, verification and tokens. Repeat while running.",
        {"id": STR, "wait": {"type": "integer", "minimum": 0, "maximum": 25}},
        ["id"],
    ),
    (
        "cancel",
        "Request cancellation of a running job. Check result and any partial edits.",
        {"id": STR},
        ["id"],
    ),
    (
        "usage",
        "Token totals by model for day and cwd. Set mcp=true for daily tool counts and response bytes on this host instead.",
        {"day": STR, "cwd": STR, "mcp": {"type": "boolean"}},
        [],
    ),
    ("models", "List visible allowed Go models.", {}, []),
]


TOOLS[0][2].update(
    sync={"type": "boolean", "description": "Incrementally ship local clean HEAD to SSH host. Use gather for local review."},
    isolate={"type": "boolean", "description": "Use a detached worktree at clean HEAD"},
    backend={"enum": ["cli", "sdk"], "type": "string"},
)
TOOLS.append(
    (
        "review",
        "Read an isolated job diff. Only apply after explicit review by providing apply_sha256.",
        {"id": STR, "offset": {"type": "integer", "minimum": 0}, "apply_sha256": STR},
        ["id"],
    )
)
TOOLS.append(
    (
        "collect",
        "Collect compact status and delivery summaries for 1-16 jobs on local or allowed SSH hosts with bounded wait. Pass prior states as known to return only changes.",
        {
            "jobs": {
                "type": "array",
                "minItems": 1,
                "maxItems": 16,
                "items": {
                    "type": "object",
                    "properties": {"id": STR, "host": STR},
                    "required": ["id"],
                    "additionalProperties": False,
                },
            },
            "wait": {"type": "integer", "minimum": 0, "maximum": 25},
            "known": {"type": "object", "additionalProperties": STR},
        },
        ["jobs"],
    )
)
DELIVERY_PREFIX = (
    "完整交付模式：请在本任务中自行完成实现，运行相关测试，修复失败用例和问题，完成一次自审，"
    "最后给出简短交付报告（改动、测试结果、遗留风险）。"
    "只处理授权范围内的文件；不要提交、推送、合并、部署或请求额外授权；遇到权限或信息阻塞时说明并停止。\n\n"
)
for _, _, props, _ in TOOLS:
    props["host"] = {
        "type": "string",
        "description": "local (default) or an allowed SSH alias from hosts",
    }
TOOLS.extend(
    [
        (
            "jobs",
            "Read compact task history and totals. Use host=all for per-host pages. Project maps a coordinator path to synced jobs, cwd filters one execution host.",
            {
                "host": STR, "project": STR, "cwd": STR, "day": STR, "status": STR,
                "pending": {"type": "boolean", "description": "Retained worktrees for inspection; not proof of unmerged changes"},
                "archive_failed": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "offset": {"type": "integer", "minimum": 0},
            },
            [],
        ),
        (
            "gather",
            "Inspect synced changes, request independent review by review_sha256, or apply a freshly checked full patch.",
            {
                "ids": {"type": "array", "items": STR, "minItems": 1, "maxItems": 4},
                "offset": {"type": "integer", "minimum": 0},
                "apply_sha256": STR,
                "mode": {"type": "string", "enum": ["summary", "files", "diff", "apply"]},
                "files": {"type": "array", "items": STR, "minItems": 1},
                "hunks": {
                    "type": "array", "minItems": 1,
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "properties": {"path": STR, "index": {"type": "integer", "minimum": 0}},
                        "required": ["path", "index"],
                    },
                },
                "cache_sha256": STR,
                "reviewer": {"type": "string", "description": "Independent local or SSH host. Pass only ids, reviewer and review_sha256."},
                "review_sha256": STR,
                "saved_commit": {"type": "string", "description": "With ids and saved_sha256 only: authorize deferred cleanup of exact results saved in this full commit."},
                "saved_sha256": STR,
            },
            ["ids"],
        ),
        (
            "integrate",
            "Verify a combined patch on a fresh isolated worktree, or apply a verified integration by id and apply_sha256.",
            {
                "ids": {"type": "array", "items": STR, "minItems": 1, "maxItems": 4},
                "sha256": STR,
                **{k: TOOLS[0][2][k] for k in ("verify", "verify_timeout", "max_repairs")},
                "id": STR,
                "apply_sha256": STR,
            },
            [],
        ),
        ("hosts", "List local and allowed SSH targets.", {}, []),
        (
            "parallel",
            "Submit up to four isolated Git tasks on selected hosts. Returns job handles.",
            {
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 4,
                    "items": {
                        "type": "object",
                        "properties": {
                            k: v
                            for k, v in TOOLS[0][2].items()
                            if k not in ("session", "retry", "isolate")
                        },
                        "required": ["cwd", "task"],
                        "additionalProperties": False,
                    },
                }
            },
            ["tasks"],
        ),
    ]
)


def job_dir(job):
    if not re.fullmatch("[0-9a-f]{32}", job):
        raise ValueError("Invalid job ID")
    folder = ROOT / job
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("Unknown job")
    return folder


def integration_info(value):
    if not isinstance(value, dict) or set(value) != {"ids", "base", "sha256"}:
        raise ValueError("Invalid integration metadata")
    ids = value["ids"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 4
        or any(not isinstance(job, str) or not job for job in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("Invalid integration IDs")
    base = value["base"]
    if not isinstance(base, str) or not re.fullmatch(
        r"[0-9a-f]{40}|[0-9a-f]{64}", base
    ):
        raise ValueError("Invalid integration baseline")
    digest = value["sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid integration digest")
    return {"ids": list(ids), "base": base, "sha256": digest}


def patch_sha256(meta):
    return hashlib.sha256(isolate.diff(meta["worktree"], meta["base"])).hexdigest()


def owns_session(session):
    if session is None:
        return True
    for folder in ROOT.glob("*"):
        try:
            meta = json.loads((folder / "meta").read_text())
            report = json.loads((folder / "result").read_text())
            if meta.get("archive_owned") is True and report.get("session") == session:
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def _git(cwd, *args):
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    proc = _POPEN(
        ["git", "-C", str(cwd), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out, err = proc.communicate()
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _common_dir(path):
    result = _git(path, "rev-parse", "--git-common-dir")
    if result.returncode:
        raise ValueError("Original worktree is not a Git worktree")
    raw = os.fsdecode(result.stdout.rstrip(b"\r\n"))
    if not raw:
        raise ValueError("Original worktree is not a Git worktree")
    common = Path(raw)
    if not common.is_absolute():
        common = path / common
    return common.resolve()


def _require_inactive(folder, directory):
    key = hashlib.sha256(os.fsencode(os.path.realpath(str(directory)))).hexdigest()
    path = folder.parent / (key + ".lock")
    try:
        lock = path.open("r")
    except FileNotFoundError:
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Original directory lock is active") from None
        fcntl.flock(lock, fcntl.LOCK_UN)


def resume_target(a):
    job = a["_resume_job"]
    if not isinstance(job, str):
        raise ValueError("Invalid resume job")
    folder = job_dir(job)
    meta = json.loads((folder / "meta").read_text())
    if not isinstance(meta, dict):
        raise ValueError("Invalid original job")
    marker = folder / "successor"
    if marker.exists():
        raise ValueError("Use successor job " + marker.read_text())
    if meta.get("peer_review") or meta.get("integration") is not None:
        raise ValueError("Peer review and integration jobs cannot be resumed")
    result_path = folder / "result"
    prior = None
    if result_path.is_file():
        try:
            prior = json.loads(result_path.read_text())
        except (OSError, ValueError):
            raise ValueError("Original job is not finished")
        if (
            not isinstance(prior, dict)
            or not isinstance(prior.get("status"), str)
            or not prior["status"].strip()
            or prior["status"] in ("running", "busy", "cancelling")
        ):
            raise ValueError("Original job is not finished")
    elif time.time() - folder.stat().st_mtime <= INTERRUPTED_AFTER:
        raise ValueError("Original job is not finished")
    if not all(isinstance(meta.get(k), str) for k in ("cwd", "worktree", "base")):
        raise ValueError("Resume requires an isolated job")
    repo = Path(meta["cwd"])
    if not repo.is_absolute() or not repo.is_dir():
        raise ValueError("Original repository is unavailable")
    worktree = Path(meta["worktree"])
    if not worktree.is_absolute() or worktree.is_symlink() or not worktree.is_dir():
        raise ValueError("Original worktree is unavailable")
    if "cwd" in a:
        given = a["cwd"]
        if not isinstance(given, str):
            raise ValueError("Absolute project directory required")
        path = Path(given)
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("Absolute project directory required")
        if path.resolve() != repo.resolve():
            raise ValueError("Resume requires the original repository")
    base = meta["base"]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
        raise ValueError("Invalid original baseline")
    if _common_dir(worktree) != _common_dir(repo):
        raise ValueError("Original worktree belongs to another repository")
    for target, message in (
        (worktree, "Original worktree baseline changed"),
        (repo, "Original repository baseline changed"),
    ):
        head = _git(target, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        if head.returncode or head.stdout.strip() != base.encode("ascii"):
            raise ValueError(message)
    if _git(repo, "cat-file", "-e", base + "^{commit}").returncode:
        raise ValueError("Original baseline unavailable")
    _require_inactive(folder, worktree)
    if prior is None:
        session = None
    else:
        session = prior.get("session")
        if session is None:
            session = meta.get("session")
    if session is not None and (
        not isinstance(session, str)
        or not re.fullmatch(r"ses_[a-zA-Z0-9_-]+", session)
    ):
        raise ValueError("Invalid original session")
    sync_job = repo.parent == folder.parent / "sources" and repo.name.startswith(
        "snapshot-"
    )
    return {
        "cwd": meta["cwd"],
        "worktree": meta["worktree"],
        "base": base,
        "session": session,
        "sync": sync_job,
    }


def summarize_round(folder):
    with (folder / "events").open(errors="replace") as f:
        return summarize(f)


def round_report(rc, summary):
    report = dict(summary)
    ok = rc == 0 and report["finished"] and not report["error"]
    report.update(status="completed" if ok else "failed", exit=rc)
    if isinstance(rc, str):
        report.update(status=rc, exit=None)
    elif not ok and not report["error"]:
        report["error"] = "Incomplete CLI output. Inspect local job events."
    report["model_status"] = report["status"]
    return report


def repair_command(meta, session, task, *, fresh_flash=False):
    choice = "flash" if fresh_flash else meta.get("model")
    if choice not in MODELS:
        raise ValueError("Unknown model")
    model = MODELS[choice]
    backend = meta.get("backend", "cli")
    if backend == "sdk":
        payload = {"task": task}
        if session is not None:
            payload["session"] = session
        return control.sdk_args(model, payload)
    if backend != "cli":
        raise ValueError("Invalid backend")
    args = [BIN, "run", "--format", "json", "--model", model]
    if session is not None:
        args.extend(["--session", session])
    args.append(task)
    return args


def run(folder):
    meta = {}
    with (folder.parent / (hashlib.sha256(os.getcwdb()).hexdigest() + ".lock")).open(
        "w"
    ) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            (folder / "tmp").write_text(json.dumps({"status": "busy"}))
            (folder / "tmp").replace(folder / "result")
            return
        try:
            args = json.load(sys.stdin)
            meta = json.loads((folder / "meta").read_text())
            if meta.get("archive_owned") and meta.get("session"):
                state = archive.set_archived(meta["session"], False)
                if state.get("status") != "success":
                    raise RuntimeError("Session restoration failed")
            integration = meta.get("integration")
            if integration is not None:
                integration = integration_info(integration)
                if not isinstance(meta.get("worktree"), str) or not isinstance(
                    meta.get("base"), str
                ):
                    raise ValueError("Integration requires an isolated worktree")
                if not isinstance(meta.get("verify"), list):
                    raise ValueError("Integration requires verify")
                report = {"status": "completed", "exit": 0}
            else:
                rc = execute(args, folder)
                report = round_report(rc, summarize_round(folder))
            if isinstance(meta.get("model"), str):
                report["model"] = meta["model"]
            configured = meta.get("verify")
            if isinstance(configured, list):
                if integration is not None:
                    limit = repair.max_repairs(meta.get("max_repairs", 0))
                else:
                    limit = repair.max_repairs(meta.get("max_repairs", 0)) if meta.get("archive_owned") else 0
                repairs = 0
                first_verify = True
                while True:
                    checked_digest = None
                    if report["status"] == "completed":
                        # Start a fresh liveness window for the verification phase.
                        os.utime(folder, None)
                        if integration is not None:
                            before = patch_sha256(meta)
                            if first_verify and before != integration["sha256"]:
                                evidence = {
                                    "status": "failed",
                                    "exit": None,
                                    "duration_ms": 0,
                                    "error": "Integration patch changed",
                                }
                            else:
                                evidence = verify.run(
                                    configured,
                                    meta.get("worktree") or meta["cwd"],
                                    folder,
                                    meta.get("verify_timeout", verify.DEFAULT_TIMEOUT),
                                    capture=repairs < limit,
                                )
                                after = patch_sha256(meta)
                                if after != before:
                                    evidence = {
                                        "status": "failed",
                                        "exit": None,
                                        "duration_ms": evidence.get("duration_ms", 0),
                                        "error": "Integration patch changed during verification",
                                    }
                                else:
                                    checked_digest = after
                            first_verify = False
                        else:
                            evidence = verify.run(
                                configured,
                                meta.get("worktree") or meta["cwd"],
                                folder,
                                meta.get("verify_timeout", verify.DEFAULT_TIMEOUT),
                                capture=repairs < limit,
                            )
                    else:
                        evidence = {
                            "status": "skipped",
                            "exit": None,
                            "duration_ms": 0,
                        }
                    feedback = getattr(evidence, "output", "")
                    if not isinstance(feedback, str):
                        feedback = ""
                    if isinstance(evidence, dict):
                        if not feedback and isinstance(evidence.get("output"), str):
                            feedback = evidence["output"]
                        clean = {
                            key: value
                            for key, value in evidence.items()
                            if key != "output"
                        }
                    else:
                        clean = {"status": "failed", "exit": None, "duration_ms": 0}
                    (folder / "verification").write_text(json.dumps(clean))
                    report["verification"] = clean
                    if report["status"] != "completed" or clean.get("status") == "passed":
                        if (
                            integration is not None
                            and report["status"] == "completed"
                            and clean.get("status") == "passed"
                        ):
                            report["verified_sha256"] = checked_digest
                        break
                    status = clean.get("status")
                    if status == "timeout":
                        report["status"] = "timeout"
                        report["exit"] = None
                        report["error"] = report.get("error") or "Verification timed out"
                        break
                    if status == "cancelled":
                        report["status"] = "cancelled"
                        report["exit"] = None
                        break
                    report["status"] = "failed"
                    if integration is not None and clean.get("error"):
                        report["error"] = report.get("error") or clean["error"]
                    else:
                        report["error"] = report.get("error") or "Verification failed"
                    exit_code = clean.get("exit")
                    normal_failure = (
                        status == "failed"
                        and isinstance(exit_code, int)
                        and not isinstance(exit_code, bool)
                        and exit_code > 0
                    )
                    session = report.get("session") or meta.get("session")
                    fresh = integration is not None and repairs == 0
                    if fresh:
                        session = None
                    can_repair = normal_failure and repairs < limit and (
                        fresh or (isinstance(session, str)
                                  and re.fullmatch(r"ses_[a-zA-Z0-9_-]+", session))
                    )
                    if not can_repair:
                        break
                    if (folder / "cancel").exists():
                        report["status"] = "cancelled"
                        report["exit"] = None
                        report["error"] = None
                        break
                    repairs += 1
                    os.utime(folder, None)
                    try:
                        prompt = repair.prompt(repairs, limit, exit_code, feedback)
                        command = repair_command(
                            meta,
                            session,
                            prompt,
                            fresh_flash=integration is not None,
                        )
                        events = folder / "events"
                        if events.is_file():
                            try:
                                shutil.copyfile(
                                    events, folder / f"events.{repairs - 1}"
                                )
                            except OSError:
                                pass
                        rc = execute(command, folder)
                        next_report = round_report(rc, summarize_round(folder))
                    except Exception as exc:  # noqa: BLE001 - stop repairs safely
                        report["status"] = "failed"
                        report["exit"] = None
                        report["error"] = type(exc).__name__
                        report["model_status"] = "failed"
                        skipped = {
                            "status": "skipped",
                            "exit": None,
                            "duration_ms": 0,
                        }
                        (folder / "verification").write_text(json.dumps(skipped))
                        report["verification"] = skipped
                        break
                    if integration is not None:
                        report["model"] = "flash"
                    report["tokens"] = repair.add_tokens(
                        report.get("tokens"), next_report.get("tokens")
                    )
                    value = next_report.get("tools")
                    if isinstance(value, int) and not isinstance(value, bool):
                        current = report.get("tools", 0)
                        if isinstance(current, int) and not isinstance(current, bool):
                            report["tools"] = current + value
                    if next_report.get("status") != "completed":
                        if isinstance(next_report.get("session"), str):
                            report["session"] = next_report["session"]
                        report["status"] = next_report["status"]
                        report["exit"] = next_report["exit"]
                        report["error"] = next_report.get("error")
                        report["model_status"] = next_report["model_status"]
                        skipped = {
                            "status": "skipped",
                            "exit": None,
                            "duration_ms": 0,
                        }
                        (folder / "verification").write_text(json.dumps(skipped))
                        report["verification"] = skipped
                        break
                    if isinstance(next_report.get("text"), str):
                        report["text"] = next_report["text"]
                    if isinstance(next_report.get("session"), str):
                        report["session"] = next_report["session"]
                    report["finished"] = next_report.get("finished", report.get("finished"))
                    report.update(
                        status="completed",
                        exit=0,
                        error=None,
                        model_status="completed",
                    )
                if "max_repairs" in meta:
                    report["repairs"] = repairs
        except Exception as exc:  # noqa: BLE001 - isolate job and RPC failures
            report = {"status": "failed", "error": type(exc).__name__}
        # Persist execution outcome before session maintenance.
        (folder / "execution").write_text(json.dumps(report))
        if report.get("status") == "completed" and report.get("session"):
            if meta.get("archive_owned"):
                report["archive"] = archive.set_archived(report["session"], True)
        (folder / "tmp").write_text(json.dumps(report))
        (folder / "tmp").replace(folder / "result")


def call(name, a):
    return control.rpc(name, a, local_call)


def local_call(name, a):
    if name == "_export":
        return control.sync_jobs.export(job_dir(a["id"]), a.get("evidence", False))
    if name == "review":
        return control.review(job_dir(a["id"]), a)
    if name == "integrate":
        import integration

        if "apply_sha256" in a:
            return integration.apply(a, job_dir(a["id"]))
        return integration.start(a, local_call)
    if name == "jobs":
        import job_list
        return job_list.query(ROOT, a)
    if name == "usage":
        if not isinstance(a.get("mcp", False), bool):
            raise ValueError("mcp must be boolean")
        if a.get("mcp"):
            if "cwd" in a:
                raise ValueError("MCP counters are host-wide")
            import metrics
            return metrics.read(ROOT, a.get("day"))
        return usage(ROOT, a.get("day"), a.get("cwd"))
    if name == "models":
        visible = subprocess.check_output(
            [BIN, "models"], text=True, timeout=20
        ).splitlines()
        return {k: v for k, v in MODELS.items() if v in visible}
    if name == "delegate":
        integration = None
        if "_integration" in a:
            if any(k in a for k in ("_resume_job", "resume", "retry", "session")):
                raise ValueError("Integration requires a fresh isolated task")
            integration = integration_info(a["_integration"])
            if a.get("isolate") is not True:
                raise ValueError("Integration requires isolate")
            if "_review_patch" not in a:
                raise ValueError("Integration requires a review patch")
            if "task" not in a:
                a = dict(a, task="Verify merged integration patch")
        resume = None
        resume_of = None
        retry_of = None
        if "_resume_job" in a:
            if "retry" in a or "session" in a:
                raise ValueError("Resume derives the session from the original job")
            if "resume" in a and a["resume"] != a["_resume_job"]:
                raise ValueError("Conflicting resume jobs")
            if "worktree" in a or "base" in a:
                raise ValueError("Resume derives the worktree from the original job")
            resume = resume_target(a)
            if resume["sync"] and a.get("isolate") is not False:
                raise ValueError("Sync job requires sync resume")
            resume_of = a["_resume_job"]
            cwd = Path(resume["cwd"])
        else:
            if "resume" in a:
                raise ValueError("Resume requires sync forwarding")
            cwd = Path(a["cwd"])
            if not cwd.is_absolute() or not cwd.is_dir():
                raise ValueError("Absolute project directory required")
            cwd = cwd.resolve()
        task = a["task"]
        if (
            not isinstance(task, str)
            or not task.strip()
            or task.lstrip().startswith("-")
        ):
            raise ValueError("Invalid prompt")
        delivery = a.get("delivery", False)
        if not isinstance(delivery, bool):
            raise ValueError("delivery must be boolean")
        command = verify.command(a["verify"]) if "verify" in a else None
        if "verify_timeout" in a and command is None:
            raise ValueError("verify_timeout requires verify")
        timeout = verify.timeout(a.get("verify_timeout")) if command else None
        if integration is not None and command is None:
            raise ValueError("Integration requires verify")
        if "max_repairs" in a:
            if command is None:
                raise ValueError("max_repairs requires verify")
            max_repairs = repair.max_repairs(a["max_repairs"])
        else:
            max_repairs = repair.DEFAULT_MAX_REPAIRS
        requested = a.get("model", "auto")
        choice = route(task, requested)
        if integration is not None:
            choice = "flash"
        failures = 0
        extra = {}
        if delivery:
            task = DELIVERY_PREFIX + task
        if resume is not None:
            extra = {"worktree": resume["worktree"], "base": resume["base"]}
            cleaned = {
                k: v
                for k, v in a.items()
                if k not in ("_resume_job", "resume", "isolate")
            }
            if resume["session"]:
                cleaned["session"] = resume["session"]
            launch = dict(cleaned, task=task)
        elif integration is not None:
            launch = dict(a, task=task)
        else:
            if a.get("isolate") and ("retry" in a or "session" in a):
                raise ValueError("New worktree requires a fresh session")
            if "retry" in a:
                if "session" in a:
                    raise ValueError("Use either retry or session")
                prev = job_dir(a["retry"])
                meta = json.loads((prev / "meta").read_text())
                marker = prev / "successor"
                if marker.exists():
                    raise ValueError("Use successor job " + marker.read_text())
                if meta.get("cwd") != str(cwd):
                    raise ValueError("Retry requires a failed job in this project")
                _require_inactive(prev, cwd)
                prior = call("result", {"id": prev.name, "wait": 0})
                if prior["status"] not in (
                    "failed",
                    "timeout",
                    "interrupted",
                ):
                    raise ValueError("Retry requires a failed job in this project")
                if "worktree" in meta:
                    raise ValueError(
                        "Inspect isolated changes and start a fresh isolated job"
                    )
                failures = meta.get("failures", 0) + 1
                retry_of = prev.name
                if prior.get("session") and prior["status"] == "failed":
                    a = dict(a, session=prior["session"])
            launch = dict(a, task=task)
        model = MODELS[choice]
        args = [BIN, "run", "--format", "json", "--model", model]
        if "session" in launch:
            if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+", launch["session"]):
                raise ValueError("Invalid session")
            args.extend(["--session", launch["session"]])
        args.append(task)
        backend = launch.get("backend", "cli")
        if backend == "sdk":
            args = control.sdk_args(model, launch)
        elif backend != "cli":
            raise ValueError("Invalid backend")
        folder = ROOT / uuid.uuid4().hex
        folder.mkdir(parents=True)
        if launch.get("isolate"):
            extra = control.checkout(folder, cwd)
            if integration is not None:
                if extra.get("base") != integration["base"]:
                    raise ValueError("Integration checkout baseline changed")
                import peer

                peer.prepare(extra["worktree"], launch["_review_patch"])
                extra["integration"] = integration
            elif "_review_patch" in launch:
                import peer
                peer.prepare(extra["worktree"], launch["_review_patch"])
                extra["peer_review"] = True
        recorded = {
            **extra,
            "archive_owned": owns_session(launch.get("session")),
            "session": launch.get("session"),
            "backend": backend,
            "started": time.time(),
            "cwd": str(cwd),
            "model": choice,
            "failures": failures,
        }
        if command is not None:
            recorded.update(
                verify=command,
                verify_timeout=timeout,
                max_repairs=max_repairs,
            )
        if delivery:
            recorded["delivery"] = True
        if resume_of is not None:
            recorded["resume_of"] = resume_of
        if retry_of is not None:
            recorded["retry_of"] = retry_of
        (folder / "meta").write_text(json.dumps(recorded))
        p = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(folder)],
            cwd=extra.get("worktree", cwd),
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=p.wait, daemon=True).start()
        with p.stdin:
            p.stdin.write(json.dumps(args).encode())
        return {"id": folder.name, "model": model, "backend": backend, **extra}
    if name not in ("result", "cancel"):
        raise ValueError("Unknown tool")
    folder = job_dir(a["id"])
    if name == "cancel" and not (folder / "result").exists():
        if time.time() - folder.stat().st_mtime > INTERRUPTED_AFTER:
            return {"status": "interrupted"}
        (folder / "cancel").touch(exist_ok=True)
        return {"status": "cancelling"}
    end = time.monotonic() + max(0, min(25, a.get("wait", 20)))
    while not (folder / "result").exists():
        if time.time() - folder.stat().st_mtime > INTERRUPTED_AFTER:
            return {"status": "interrupted"}
        if time.monotonic() >= end:
            return {"status": "running"}
        time.sleep(0.2)
    return json.loads((folder / "result").read_text())


def serve():
    for line in sys.stdin:
        msg = {}
        tool = data = None
        try:
            msg = json.loads(line)
            if "id" not in msg:
                continue
            method = msg["method"]
            p = msg.get("params", {})
            if method == "initialize":
                res = {
                    "protocolVersion": p["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "opencode-worker", "version": "0.13.0"},
                }
            elif method == "tools/list":
                res = {
                    "tools": [
                        {
                            "name": n,
                            "description": d,
                            "inputSchema": {
                                "type": "object",
                                "properties": s,
                                "required": r,
                                "additionalProperties": False,
                            },
                        }
                        for n, d, s, r in TOOLS
                    ]
                }
            elif method == "tools/call":
                tool = p["name"]
                data = call(tool, p.get("arguments", {}))
                res = {
                    "content": [
                        {"type": "text", "text": json.dumps(data, ensure_ascii=False)}
                    ]
                }
            elif method == "ping":
                res = {}
            else:
                raise ValueError("Unsupported method")
            reply = {"result": res}
        except Exception as exc:  # noqa: BLE001 - isolate job and RPC failures
            reply = {"error": {"code": -32602, "message": str(exc)[:250]}}
        line = json.dumps(dict(reply, jsonrpc="2.0", id=msg.get("id")))
        print(line, flush=True)
        if tool is not None:
            try:
                import metrics
                metrics.record(ROOT, tool, data, len(line.encode("utf-8")) + 1, error="error" in reply)
            except Exception:
                pass  # Metrics never change a tool's result.


if __name__ == "__main__":
    control.configure()
    if sys.argv[1:] == ["--rpc"]:
        control.single(local_call)
    elif len(sys.argv) == 2:
        run(Path(sys.argv[1]))
    else:
        serve()
