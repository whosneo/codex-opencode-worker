"""Local stdio MCP adapter for OpenCode 2. Python 3.9+, no dependencies."""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import control
import archive
from lifecycle import execute
from policy import route, usage
from summary import summarize

os.umask(0o077)
ROOT = Path.home() / ".local/state/opencode-worker-v2"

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
        "Start an OpenCode Go task on the chosen host. Return job ID. Use only for authorized project work. Optional session resumes prior work.",
        {
            "cwd": STR,
            "task": STR,
            "model": {"type": "string", "enum": ["auto", *MODELS]},
            "session": STR,
            "retry": {
                "type": "string",
                "description": "Previous failed job ID in this directory. Send a fresh corrective task after inspecting changes. Two failures promote auto to Pro.",
            },
        },
        ["cwd", "task"],
    ),
    (
        "result",
        "Wait up to 25 seconds for compact results including session and tokens. Repeat while running.",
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
        "Token totals by model on this host. Optional local day YYYY-MM-DD and absolute cwd.",
        {"day": STR, "cwd": STR},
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
for _, _, props, _ in TOOLS:
    props["host"] = {
        "type": "string",
        "description": "local (default) or an allowed SSH alias from hosts",
    }
TOOLS.extend(
    [
        (
            "gather",
            "Combine completed synced jobs locally. Read all pages before applying by SHA256.",
            {
                "ids": {"type": "array", "items": STR, "minItems": 1, "maxItems": 4},
                "offset": {"type": "integer", "minimum": 0},
                "apply_sha256": STR,
            },
            ["ids"],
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


def run(folder):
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
            rc = execute(args, folder)
            with (folder / "events").open(errors="replace") as f:
                report = summarize(f)
            ok = rc == 0 and report["finished"] and not report["error"]
            report.update(status="completed" if ok else "failed", exit=rc)
            if isinstance(rc, str):
                report.update(status=rc, exit=None)
            elif not ok and not report["error"]:
                report["error"] = "Incomplete CLI output. Inspect local job events."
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
        return control.sync_jobs.export(job_dir(a["id"]))
    if name == "review":
        return control.review(job_dir(a["id"]), a)
    if name == "usage":
        return usage(ROOT, a.get("day"), a.get("cwd"))
    if name == "models":
        visible = subprocess.check_output(
            [BIN, "models"], text=True, timeout=20
        ).splitlines()
        return {k: v for k, v in MODELS.items() if v in visible}
    if name == "delegate":
        cwd = Path(a["cwd"])
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("Absolute project directory required")
        cwd = cwd.resolve()
        requested = a.get("model", "auto")
        choice = route(a["task"], requested)
        failures = 0
        extra = {}
        if a.get("isolate") and ("retry" in a or "session" in a):
            raise ValueError("New worktree requires a fresh session")
        if "retry" in a:
            if "session" in a:
                raise ValueError("Use either retry or session")
            prev = job_dir(a["retry"])
            meta = json.loads((prev / "meta").read_text())
            prior = call("result", {"id": prev.name, "wait": 0})
            if meta["cwd"] != str(cwd) or prior["status"] not in (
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
            if requested == "auto" and (failures >= 2 or meta["model"] == "pro"):
                choice = "pro"
            if prior.get("session") and prior["status"] == "failed":
                a = dict(a, session=prior["session"])
        model = MODELS[choice]
        args = [BIN, "run", "--format", "json", "--model", model]
        if "session" in a:
            if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+", a["session"]):
                raise ValueError("Invalid session")
            args.extend(["--session", a["session"]])
        if not a["task"].strip() or a["task"].lstrip().startswith("-"):
            raise ValueError("Invalid prompt")
        args.append(a["task"])
        backend = a.get("backend", "cli")
        if backend == "sdk":
            args = control.sdk_args(model, a)
        elif backend != "cli":
            raise ValueError("Invalid backend")
        folder = ROOT / uuid.uuid4().hex
        folder.mkdir(parents=True)
        if a.get("isolate"):
            extra = control.checkout(folder, cwd)
        (folder / "meta").write_text(
            json.dumps(
                {
                    **extra,
                    "archive_owned": owns_session(a.get("session")),
                    "session": a.get("session"),
                    "backend": backend,
                    "started": time.time(),
                    "cwd": str(cwd),
                    "model": choice,
                    "failures": failures,
                }
            )
        )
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
        if time.time() - folder.stat().st_mtime > 1850:
            return {"status": "interrupted"}
        (folder / "cancel").touch(exist_ok=True)
        return {"status": "cancelling"}
    end = time.monotonic() + max(0, min(25, a.get("wait", 20)))
    while not (folder / "result").exists():
        if time.time() - folder.stat().st_mtime > 1850:
            return {"status": "interrupted"}
        if time.monotonic() >= end:
            return {"status": "running"}
        time.sleep(0.2)
    return json.loads((folder / "result").read_text())


def serve():
    for line in sys.stdin:
        msg = {}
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
                    "serverInfo": {"name": "opencode-worker", "version": "0.8.0"},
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
                data = call(p["name"], p.get("arguments", {}))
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
        print(json.dumps(dict(reply, jsonrpc="2.0", id=msg.get("id"))), flush=True)


if __name__ == "__main__":
    control.configure()
    if sys.argv[1:] == ["--rpc"]:
        control.single(local_call)
    elif len(sys.argv) == 2:
        run(Path(sys.argv[1]))
    else:
        serve()
