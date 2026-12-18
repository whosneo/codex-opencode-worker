---
name: opencode-worker
description: Delegate substantial coding, repository exploration and testing to this host's OpenCode Go DeepSeek via opencode-worker MCP when the user wants OpenCode delegation or has established that preference. Codex plans and independently verifies.
---

Use models to check availability. Use delegate with absolute cwd on the current host, task and optional model (auto by default, flash for routine work, pro for difficult diagnosis). Keep concurrent writes separate. Explicitly state allowed files, acceptance tests and a short report format. Keep credentials and unrelated private data out of prompts. Delegate only authorized work. OpenCode uses its own permissions and sends context to Go. Never use it to bypass restrictions.

Save the returned job ID. Call result with id and wait 25 until terminal. Inspect errors and actual changes. Resume with the same cwd and the returned session for targeted corrections. Never substitute direct paid providers. If permissions block edits, request a proposed patch and review it locally. Run independent checks before reporting success. For remote Codex sessions use the host-local server in that session.

For failed, timeout or interrupted jobs, inspect partial edits and check that execution has stopped before delegating a correction with retry set to the previous job ID and a fresh task in the same directory. Omit session when using retry. Auto promotes to Pro on the second consecutive failure. Do not retry busy jobs until the directory is free. To stop a task use cancel, then result and check the project. For usage reports call usage with optional local day (YYYY-MM-DD) and absolute cwd. Counts are local, not billing data.
