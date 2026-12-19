---
name: opencode-worker
description: Delegate substantial coding, repository exploration and testing to this host's OpenCode Go DeepSeek via opencode-worker MCP when the user wants OpenCode delegation or has established that preference. Codex plans and independently verifies.
---

Use models to check availability. Prefer one complete dispatch instead of step-by-step direction: call delegate with absolute cwd, a full task covering allowed files and acceptance tests, and prefer delivery true to require implement, test, fix, self-review and a brief delivery report. auto always selects Flash; pass model "pro" explicitly only on explicit user request. Add verify as an argv array (shell=False, project cwd, optional verify_timeout) when an independent post-model command is useful. Never include credentials or unrelated private data. OpenCode uses its own permissions and sends context to Go; never use it to bypass restrictions.

Do not poll each job continuously. Submit independent changes together with parallel (1–4 isolated tasks; each item accepts delivery, verify and verify_timeout), saving each id and host. Then collect jobs in one call with bounded wait (0–25 seconds) across local and whitelisted SSH hosts. Pass the previous states map as known so unchanged jobs are omitted from the next result. collect has no active wake or push; call it again occasionally. For a single job or targeted diagnosis, result with id and wait remains available.

Read each compact item carefully. state and model_completed describe model execution, verification.status/verified describe the caller's verification command, and review "pending" means human inspection is still required. verified true, verification_passed and completed never mean the change was accepted or applied. If verification failed, timed out or was cancelled, inspect partial edits and verification status; never report acceptance. Inspect errors and actual changes before reporting success, and run independent checks.

Resume with the same cwd and returned session for targeted corrections. For failed, timeout or interrupted jobs, inspect partial edits and confirm execution stopped before a fresh delegate with retry set to the previous job id and omit session. Retry keeps Flash for auto; only explicit model "pro" uses Pro. Do not retry busy jobs until the directory is free. Use cancel to stop a job, then result and inspect the project; cancellation and timeouts stop only the task process group and do not roll back files. For usage reports call usage with optional local day (YYYY-MM-DD) and absolute cwd; counts are local, not billing data.

Use hosts to discover allowed targets. Use only requested hosts with absolute paths on that machine. Keep host and id together for all follow-ups. CLI is default; use backend sdk only when requested or testing the V2 service. Never replay an uncertain SSH submission without checking the target.

For independent changes in clean Git repositories use parallel with 1–4 tasks, or delegate with isolate true. Each starts from HEAD without untracked files. Check each result separately. Review isolated edits with review and follow next offsets. Inspect the full diff, confirm authorization and tests before sending apply_sha256. Do not assume automatic merge or deletion or commit. Inspect failed isolated jobs in the returned worktree instead of using retry.

For authorized cross-host development from a local clean Git root, set sync true per remote delegate or parallel item and pass the local cwd. Confirm the entire tracked HEAD is shareable with each target. delivery, verify and verify_timeout flow through sync and parallel; result and collect return the remote evidence. Keep host and id for follow-up. Once completed, call gather on the coordinator with ids from one repository and base. Read every page via offset and next, inspect individual jobs on conflict, and verify scope before repeating gather with identical ids and apply_sha256. Run tests locally. Never use remote review apply to integrate into the local project.

Sync automatically reuses the last Git tree. Check sync_mode and pack_bytes for transfer diagnostics. A fallback is safe only on explicit pre-launch cache miss. Never replay an uncertain submission.

Check snapshot_reused and cleanup on sync responses. Reused snapshots share Git metadata. Avoid commits and cross-worktree operations. Automatic cleanup only targets old clean synchronized copies. Never force-remove pending work.

Successful worker-owned sessions archive automatically. Inspect archive.status in results. Resume using the returned session as usual. External and legacy sessions retain their archive state.
