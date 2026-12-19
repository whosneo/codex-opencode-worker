import json
import signal
import subprocess

signal.alarm(40)
p = subprocess.Popen(
    ["codex", "app-server"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    text=True,
)


def rpc(method, params, id):
    print(
        json.dumps({"method": method, "params": params, "id": id, "jsonrpc": "2.0"}),
        file=p.stdin,
        flush=True,
    )
    for line in p.stdout:
        x = json.loads(line)
        if x.get("id") == id:
            if "error" in x:
                raise RuntimeError(x["error"])
            return x["result"]


try:
    rpc("initialize", {"clientInfo": {"name": "localcheck", "version": "1.0"}}, 1)
    print('{"method":"initialized","jsonrpc":"2.0"}', file=p.stdin, flush=True)
    r = rpc("mcpServerStatus/list", {}, 2)
    print(
        "MCP",
        [
            (x["name"], list(x["tools"]))
            for x in r["data"]
            if x["name"] == "opencode-worker"
        ],
    )
    s = rpc("skills/list", {"forceReload": True}, 3)
    print(
        "Skill",
        [
            (x["name"], x.get("enabled"))
            for a in s["data"]
            for x in a["skills"]
            if x["name"].split(":")[-1] == "opencode-worker"
        ],
    )
    assert any(
        x["name"] == "opencode-worker"
        and set(x["tools"])
        == {
            "models",
            "delegate",
            "result",
            "usage",
            "cancel",
            "review",
            "hosts",
            "parallel",
            "jobs",
            "gather",
            "integrate",
            "collect",
        }
        for x in r["data"]
    )
    assert any(
        x["name"].split(":")[-1] == "opencode-worker" and x.get("enabled")
        for a in s["data"]
        for x in a["skills"]
    )
finally:
    p.terminate()
