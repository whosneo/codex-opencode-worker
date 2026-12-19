"""Compact batch status and delivery summaries with change markers."""

import hashlib
import json
import math
from concurrent.futures import ThreadPoolExecutor

MAX_JOBS = 16
MAX_WAIT = 25
SUMMARY_LIMIT = 600
ERROR_LIMIT = 300


def _validate(args, default_host):
    jobs = args.get("jobs")
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= MAX_JOBS:
        raise ValueError("jobs must be a list of 1 to 16 entries")
    wait = args.get("wait", 20)
    if isinstance(wait, bool) or not isinstance(wait, int) or not 0 <= wait <= MAX_WAIT:
        raise ValueError("wait must be an integer from 0 to 25")
    known = args.get("known")
    if known is not None and (
        not isinstance(known, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in known.items())
    ):
        raise ValueError("known must map job IDs to markers")
    items = []
    seen = set()
    for raw in jobs:
        if not isinstance(raw, dict):
            raise ValueError("Each job must be an object")
        job_id = raw.get("id")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("Each job requires an ID")
        if job_id in seen:
            raise ValueError("Duplicate job IDs")
        seen.add(job_id)
        host = raw.get("host", default_host)
        if not isinstance(host, str) or not host:
            raise ValueError("Invalid host")
        items.append({"id": job_id, "host": host})
    return items, wait, known


def _tokens(raw):
    if not isinstance(raw, dict):
        return None
    out = {}
    for key in ("input", "output", "reasoning", "cache_read", "cache_write"):
        value = raw.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            out[key] = value
    return out or None


def _compact(item, data):
    status = data.get("status")
    if not isinstance(status, str) or not status:
        status = "unknown"
    record = {
        "id": item["id"],
        "host": item["host"],
        "status": status,
        "state": status,
        "model_status": None,
        "model_completed": False,
        "verified": None,
        "review": None,
        "verification": None,
        "summary": "",
        "error": None,
        "session": None,
        "model": None,
        "tokens": None,
    }
    if status == "running":
        return record

    model_status = data.get("model_status")
    if not isinstance(model_status, str) or not model_status:
        model_status = status
    model_completed = model_status == "completed"
    raw_v = data.get("verification")
    verification = None
    verified = None
    if isinstance(raw_v, dict):
        vstatus = raw_v.get("status")
        if not isinstance(vstatus, str) or not vstatus:
            vstatus = "failed"
        verified = vstatus == "passed"
        verification = {
            "status": vstatus,
            "exit": raw_v.get("exit")
            if isinstance(raw_v.get("exit"), int)
            and not isinstance(raw_v.get("exit"), bool)
            else None,
            "duration_ms": raw_v.get("duration_ms")
            if isinstance(raw_v.get("duration_ms"), int)
            and not isinstance(raw_v.get("duration_ms"), bool)
            else None,
        }
        if isinstance(raw_v.get("error"), str):
            verification["error"] = raw_v["error"][:ERROR_LIMIT]

    if not model_completed:
        state = model_status
    elif verification is None:
        state = "awaiting_review"
    elif verification["status"] == "passed":
        state = "verification_passed"
    elif verification["status"] in ("failed", "timeout", "cancelled", "skipped"):
        state = "verification_" + verification["status"]
    else:
        state = "verification_failed"

    text = data.get("text")
    error = data.get("error")
    record.update(
        state=state,
        model_status=model_status,
        model_completed=model_completed,
        verified=verified,
        review="pending" if model_completed else None,
        verification=verification,
        summary=text[:SUMMARY_LIMIT] if isinstance(text, str) else "",
        error=error[:ERROR_LIMIT] if isinstance(error, str) else None,
        session=data.get("session")
        if isinstance(data.get("session"), str)
        else None,
        model=data.get("model") if isinstance(data.get("model"), str) else None,
        tokens=_tokens(data.get("tokens")),
    )
    if verified and isinstance(data.get("verified_sha256"), str):
        record["verified_sha256"] = data["verified_sha256"]
    return record


def _marker(record):
    raw = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def run(args, query, default_host="local"):
    """Query each job once in parallel, then return only records changed from known."""
    items, wait, known = _validate(args, default_host)
    if not callable(query):
        raise TypeError("query must be callable")

    def ask(item):
        try:
            data = query(item, wait)
            if not isinstance(data, dict):
                raise ValueError("Invalid result")
            return _compact(item, data)
        except Exception as exc:  # noqa: BLE001 - isolate per-job collection errors
            record = _compact(
                item, {"status": "error", "error": str(exc) or type(exc).__name__}
            )
            return record

    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        results = list(pool.map(ask, items))

    records = []
    states = {}
    for record in results:
        marker = _marker(record)
        states[record["id"]] = marker
        record["marker"] = marker
        if known is None or known.get(record["id"]) != marker:
            records.append(record)
    return {"jobs": records, "states": states}
