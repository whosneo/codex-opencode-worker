"""Forward worker RPC calls to allowed SSH hosts. Python 3.9+, stdlib only."""

import json
import os
import re
import subprocess

ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
COMMAND = "python3 -B ~/Projects/codex-opencode-worker/scripts/worker.py --rpc"


def hosts():
    result = []
    for item in os.environ.get("OPENCODE_WORKER_HOSTS", "").split(","):
        alias = item.strip()
        if not alias:
            continue
        if not ALIAS.fullmatch(alias) or alias.lower() == "local":
            raise ValueError("Invalid host alias")
        if alias not in result:
            result.append(alias)
    return result


def forward(host, name, args):
    if host not in hosts():
        raise ValueError("Host not allowed")
    try:
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                host,
                COMMAND,
            ],
            input=json.dumps({"name": name, "args": args}),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=50,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("Remote request timed out") from None
    if proc.returncode != 0:
        raise ValueError("Remote request failed")
    try:
        reply = json.loads(proc.stdout)
    except (TypeError, ValueError):
        raise ValueError("Invalid remote response") from None
    if not isinstance(reply, dict) or len(reply) != 1:
        raise ValueError("Invalid remote response")
    if "error" in reply:
        error = reply["error"]
        raise ValueError(error if isinstance(error, str) else "Remote error")
    if "data" in reply:
        return reply["data"]
    raise ValueError("Invalid remote response")
