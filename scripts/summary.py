import json


def summarize(lines):
    s = {
        "session": None,
        "text": "",
        "error": None,
        "tokens": {
            "input": 0,
            "output": 0,
            "reasoning": 0,
            "cache_read": 0,
            "cache_write": 0,
        },
        "tools": 0,
        "finished": False,
    }
    for raw in lines:
        if not isinstance(raw, str):
            continue
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("sessionID"):
            s["session"] = ev["sessionID"]
        t = ev.get("type")
        p = ev.get("part")
        if isinstance(p, dict):
            pt = p.get("type")
            if t == "tool_use" or pt in ("tool", "tool_use"):
                s["tools"] += 1
            if t == "text":
                txt = p.get("text")
                if isinstance(txt, str):
                    s["text"] = txt
            if t == "step_finish" or pt == "step_finish":
                if p.get("reason") == "stop":
                    s["finished"] = True
                tk = p.get("tokens")
                if isinstance(tk, dict):
                    for k in ("input", "output", "reasoning"):
                        if isinstance(tk.get(k), (int, float)) and not isinstance(
                            tk.get(k), bool
                        ):
                            s["tokens"][k] += int(tk[k])
                    c = tk.get("cache")
                    if isinstance(c, dict):
                        for k, d in (("read", "cache_read"), ("write", "cache_write")):
                            if isinstance(c.get(k), (int, float)) and not isinstance(
                                c.get(k), bool
                            ):
                                s["tokens"][d] += int(c[k])
        err = ev.get("error")
        if isinstance(err, dict):
            err = err.get("message") or err.get("name") or "OpenCode error"
        if t == "error" and not err:
            err = "OpenCode error"
        if isinstance(err, str) and err:
            s["error"] = err[:300]
    if s["text"]:
        s["text"] = s["text"][:1500]
    return s
