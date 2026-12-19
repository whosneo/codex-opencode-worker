import json
import subprocess
import sys
import tempfile
from pathlib import Path

p = subprocess.Popen(
    [sys.executable, "-B", str(Path(__file__).with_name("worker.py"))],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    text=True,
)


def rpc(method, **params):
    print(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}),
        file=p.stdin,
        flush=True,
    )
    r = json.loads(p.stdout.readline())
    assert "result" in r, r
    return r["result"]


def call(name, **args):
    return json.loads(
        rpc("tools/call", name=name, arguments=args)["content"][0]["text"]
    )


def job(task, **kw):
    j = call(
        "delegate",
        backend="sdk" if "--sdk" in sys.argv else "cli",
        cwd=d,
        task=task,
        **kw,
    )
    print(j, flush=True)
    for _ in range(6):
        r = call("result", id=j["id"], wait=25)
        if r["status"] != "running":
            print(str(r)[:450], flush=True)
            assert r["status"] == "completed"
            if "--archive" in sys.argv:
                assert r.get("archive", {}).get("status") == "success", r.get("archive")
            return r
    raise TimeoutError


rpc("initialize", protocolVersion="2025-06-18")
tools = {tool["name"] for tool in rpc("tools/list")["tools"]}
assert "integrate" in tools and "jobs" in tools and len(tools) == 12
assert set(call("models")) == {"flash", "pro"}
if "--live" in sys.argv:
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "check.txt"
        r = job(
            "Use your edit or write tool to create only check.txt here containing GO_OK. Remember codeword SUN42. Reply DONE."
        )
        assert f.read_text().strip() == "GO_OK"
        r = job(
            "No tools. Reply only the codeword from my last request.",
            session=r["session"],
        )
        assert "SUN42" in r["text"]
        counts = call("usage", cwd=d)
        assert counts["flash"]["jobs"] == 2, counts
        assert counts["flash"]["tokens"]["input"] > 0
        print("usage verified", counts["flash"]["jobs"])
p.stdin.close()
assert p.wait() == 0
print("PASS")
