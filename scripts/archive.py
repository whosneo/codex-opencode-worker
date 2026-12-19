"""Archive OpenCode sessions through the Node SDK."""

import json
import os
import shutil
import subprocess
from pathlib import Path

TIMEOUT = 10
FAILED = "Archive request failed"


def _command(session, archived):
    node = os.environ.get("OPENCODE_WORKER_NODE") or shutil.which("node")
    script = Path(__file__).resolve().with_name("archive.mjs")
    if not node or not (script.parent.parent / "node_modules/@opencode/client").is_dir():
        raise ValueError("SDK unavailable")
    return [node, str(script), session, "true" if archived else "false"]


def set_archived(session, archived):
    if not isinstance(session, str) or not session.strip():
        return {"status": "error", "error": "Invalid session"}
    if not isinstance(archived, bool):
        return {"status": "error", "error": "Invalid archived flag"}
    try:
        result = subprocess.run(
            _command(session.strip(), archived),
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "Archive request timed out"}
    except Exception:  # noqa: BLE001 - never expose paths, commands or credentials
        return {"status": "error", "error": FAILED}
    if result.returncode != 0:
        return {"status": "error", "error": FAILED}
    try:
        response = json.loads(result.stdout)
    except (TypeError, ValueError):
        return {"status": "error", "error": FAILED}
    if isinstance(response, dict) and response.get("status") == "success":
        return {"status": "success"}
    return {"status": "error", "error": FAILED}
