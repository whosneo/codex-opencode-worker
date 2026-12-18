"""Local stdio MCP adapter for OpenCode 2. Python 3.9+, no dependencies."""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from summary import summarize

os.umask(0o077)
ROOT = Path.home() / ".local/state/opencode-worker-v2"
ROOT.mkdir(parents=True, exist_ok=True)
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
        "Start a local OpenCode Go task. Return job ID. Use only for authorized project work. Optional session resumes prior work.",
        {
            "cwd": STR,
            "task": STR,
            "model": {"type": "string", "enum": list(MODELS)},
            "session": STR,
        },
        ["cwd", "task"],
    ),
    (
        "result",
        "Wait up to 25 seconds for compact results including session and tokens. Repeat while running.",
        {"id": STR, "wait": {"type": "integer", "minimum": 0, "maximum": 25}},
        ["id"],
    ),
    ("models", "List visible allowed Go models.", {}, []),
]


def run(folder):
    with (ROOT / (hashlib.sha256(os.getcwdb()).hexdigest() + ".lock")).open(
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
            with (folder / "events").open("w") as out:
                rc = subprocess.run(
                    args,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    timeout=1800,
                ).returncode
            with (folder / "events").open(errors="replace") as f:
                report = summarize(f)
            ok = rc == 0 and report["finished"] and not report["error"]
            report.update(status="completed" if ok else "failed", exit=rc)
            if not ok and not report["error"]:
                report["error"] = "Incomplete CLI output. Inspect local job events."
        except Exception as exc:  # noqa: BLE001 - isolate job and RPC failures
            report = {"status": "failed", "error": type(exc).__name__}
        (folder / "tmp").write_text(json.dumps(report))
        (folder / "tmp").replace(folder / "result")


def call(name, a):
    if name == "models":
        visible = subprocess.check_output(
            [BIN, "models"], text=True, timeout=20
        ).splitlines()
        return {k: v for k, v in MODELS.items() if v in visible}
    if name == "delegate":
        cwd = Path(a["cwd"])
        if not cwd.is_absolute() or not cwd.is_dir():
            raise ValueError("Absolute project directory required")
        model = MODELS[a.get("model", "flash")]
        args = [BIN, "run", "--format", "json", "--model", model]
        if "session" in a:
            if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+", a["session"]):
                raise ValueError("Invalid session")
            args.extend(["--session", a["session"]])
        if not a["task"].strip() or a["task"].lstrip().startswith("-"):
            raise ValueError("Invalid prompt")
        args.append(a["task"])
        folder = ROOT / uuid.uuid4().hex
        folder.mkdir()
        p = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(folder)],
            cwd=cwd,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with p.stdin:
            p.stdin.write(json.dumps(args).encode())
        return {"id": folder.name, "model": model}
    if name != "result" or not re.fullmatch("[0-9a-f]{32}", a["id"]):
        raise ValueError("Invalid tool or ID")
    folder = ROOT / a["id"]
    if not folder.is_dir():
        raise ValueError("Unknown job")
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
                    "serverInfo": {"name": "opencode-worker", "version": "0.2.0"},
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
    if len(sys.argv) == 2:
        run(Path(sys.argv[1]))
    else:
        serve()
