---
name: opencode-worker
description: Delegate substantial coding, repository exploration and testing to this host's OpenCode Go DeepSeek via opencode-worker MCP when the user wants OpenCode delegation or has established that preference. Codex plans and independently verifies.
---

Use models to check availability. Use delegate with absolute cwd on the current host, task and optional model (auto by default, flash for routine work, pro for difficult diagnosis). Keep concurrent writes separate. Explicitly state allowed files, acceptance tests and a short report format. Keep credentials and unrelated private data out of prompts. Delegate only authorized work. OpenCode uses its own permissions and sends context to Go. Never use it to bypass restrictions.

Save the returned job ID. Call result with id and wait 25 until terminal. Inspect errors and actual changes. Resume with the same cwd and the returned session for targeted corrections. Never substitute direct paid providers. If permissions block edits, request a proposed patch and review it locally. Run independent checks before reporting success. For remote Codex sessions use the host-local server in that session.

For failed, timeout or interrupted jobs, inspect partial edits and check that execution has stopped before delegating a correction with retry set to the previous job ID and a fresh task in the same directory. Omit session when using retry. Auto promotes to Pro on the second consecutive failure. Do not retry busy jobs until the directory is free. To stop a task use cancel, then result and check the project. For usage reports call usage with optional local day (YYYY-MM-DD) and absolute cwd. Counts are local, not billing data.

Use hosts to discover allowed targets. Use the requested host only, with absolute paths on that machine. Keep host and id together for all follow-ups. CLI is default. Use backend sdk when requested or when testing the V2 service. Do not replay an uncertain SSH submission without checking the target.

For independent changes in clean Git repositories use parallel with 1–4 tasks, or delegate with isolate true. Each starts from HEAD without untracked files. Check each result separately. Review isolated edits with review and follow next offsets. Inspect the full diff, confirm authorization and tests before sending apply_sha256. Do not assume automatic merge or deletion. Inspect failed isolated jobs in the returned worktree instead of using retry.

For authorized cross-host development from a local clean Git root, set sync true per remote delegate or parallel item and pass the local cwd. Confirm the entire tracked HEAD is shareable with each target. Keep host and id for result. Once completed, call gather on the coordinator with ids from one repository and base. Read every page via offset and next, inspect individual jobs on conflict, and verify scope before repeating gather with identical ids and apply_sha256. Run tests locally. Never use remote review apply to integrate into the local project.

Sync automatically reuses the last Git tree. Check sync_mode and pack_bytes for transfer diagnostics. A fallback is safe only on explicit pre-launch cache miss. Never replay an uncertain submission.

Check snapshot_reused and cleanup on sync responses. Reused snapshots share Git metadata. Avoid commits and cross-worktree operations. Automatic cleanup only targets old clean synchronized copies. Never force-remove pending work.

Successful worker-owned sessions archive automatically. Inspect archive.status in results. Resume using the returned session as usual. External and legacy sessions retain their archive state.
