import { OpenCode } from "@opencode/client";
import { Service } from "@opencode/client/service";
import { pathToFileURL } from "node:url";

const POLL_MS = 400;
const TIMEOUT_MS = 30 * 60 * 1000;

class Fail extends Error {
  constructor(message, code = 1) {
    super(message);
    this.code = code;
  }
}

const SAFE = {
  SessionNotFoundError: "Session not found",
  MessageNotFoundError: "Message not found",
  SessionBusyError: "Session busy",
  ModelNotFoundError: "Model not found",
  ProviderNotFoundError: "Provider not found",
  UnsupportedModelError: "Model not supported",
  UnauthorizedError: "OpenCode service unauthorized",
  ForbiddenError: "OpenCode service refused request",
  ServiceUnavailableError: "OpenCode service unavailable",
  AgentNotFoundError: "Agent not found",
  ProviderRequestError: "Provider request failed",
};

function num(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function abortCheck(signal) {
  if (signal?.aborted) throw new Fail("Interrupted", 130);
}

function wait(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new Fail("Interrupted", 130));
    const onAbort = () => {
      clearTimeout(timer);
      reject(new Fail("Interrupted", 130));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function parseModel(key) {
  if (!["opencode-go/deepseek-v4.1-flash", "opencode-go/deepseek-v4-pro"].includes(key)) {
    throw new Fail("Unsupported model", 2);
  }
  const [providerID, id] = key.split("/");
  return { providerID, id };
}

function tokens(t) {
  const value = (v) => num(v) ?? 0;
  const cache = t && typeof t === "object" && t.cache && typeof t.cache === "object" ? t.cache : {};
  return {
    input: value(t?.input),
    output: value(t?.output),
    reasoning: value(t?.reasoning),
    cache: { read: value(cache.read), write: value(cache.write) },
  };
}

function emitAssistant(emit, sessionID, message) {
  let failed = false;
  const content = Array.isArray(message.content) ? message.content : [];
  for (const part of content) {
    if (!part || typeof part !== "object") continue;
    if (part.type === "text" && typeof part.text === "string" && part.text !== "") {
      emit({ sessionID, type: "text", part: { type: "text", text: part.text } });
    } else if (part.type === "tool") {
      emit({ sessionID, type: "tool_use", part: { type: "tool_use" } });
    }
  }
  const hasError = message.error !== undefined && message.error !== null;
  if (message.finish === "error" || hasError) failed = true;
  const reason = typeof message.finish === "string" && message.finish ? message.finish : "unknown";
  emit({
    sessionID,
    type: "step_finish",
    part: { type: "step_finish", reason, tokens: tokens(message.tokens) },
  });
  return { failed, stopped: reason === "stop" };
}

async function stopSession(client, sessionID) {
  if (!client?.session || typeof client.session.interrupt !== "function") return;
  const options = typeof AbortSignal.timeout === "function" ? { signal: AbortSignal.timeout(2000) } : undefined;
  await Promise.resolve()
    .then(() => client.session.interrupt({ sessionID, resume: false }, options))
    .catch(() => {});
}

function safeFail(err, signal) {
  if (err instanceof Fail) return err;
  if (signal?.aborted) return new Fail("Interrupted", 130);
  if (err && typeof err === "object") {
    if (err.name === "ClientError") {
      return new Fail(err.reason === "Transport" ? "OpenCode transport failed" : "OpenCode request failed");
    }
    if (typeof err.name === "string" && typeof SAFE[err.name] === "string") {
      return new Fail(SAFE[err.name]);
    }
  }
  return new Fail("OpenCode request failed");
}

export async function run(argv, options = {}) {
  const {
    discover = () => Service.discover(),
    make = OpenCode.make,
    cwd = process.cwd(),
    write = (event) => process.stdout.write(JSON.stringify(event) + "\n"),
    signal,
    pollMs = POLL_MS,
    timeoutMs = TIMEOUT_MS,
  } = options;
  const emit = (event) => write(event);
  let sessionID = null;
  let client = null;
  let armed = false;
  let completed = false;

  try {
    if (!Array.isArray(argv) || argv.length !== 3) throw new Fail("Invalid arguments", 2);
    const [modelKey, sessionArg, task] = argv;
    if (typeof modelKey !== "string" || typeof sessionArg !== "string" || typeof task !== "string") {
      throw new Fail("Invalid arguments", 2);
    }
    if (!task.trim()) throw new Fail("Invalid arguments", 2);
    const model = parseModel(modelKey);
    const resumeID = sessionArg.trim();
    abortCheck(signal);

    const endpoint = await discover();
    abortCheck(signal);
    if (!endpoint || typeof endpoint.url !== "string" || !endpoint.url) {
      throw new Fail("OpenCode service unavailable");
    }
    const headers = Service.headers(endpoint);
    client = make(headers ? { baseUrl: endpoint.url, headers } : { baseUrl: endpoint.url });
    abortCheck(signal);
    if (!client?.session || typeof client.session.create !== "function" || typeof client.session.prompt !== "function") {
      throw new Fail("OpenCode service unavailable");
    }
    const req = signal ? { signal } : undefined;

    if (resumeID) {
      sessionID = resumeID;
      const previous = await client.session.get({ sessionID }, req);
      if (previous.location.directory !== cwd) throw new Fail("Session belongs to another directory");
      if ((await client.session.active(req))[sessionID]) throw new Fail("Session busy");
      await client.session.switchModel({ sessionID, model }, req);
    } else {
      const info = await client.session.create({ model, location: { directory: cwd } }, req);
      if (!info || typeof info.id !== "string" || !info.id) throw new Fail("OpenCode request failed");
      sessionID = info.id;
    }
    const selected = (await client.session.get({ sessionID }, req)).model;
    if (selected?.providerID !== model.providerID || selected.id !== model.id) {
      throw new Fail("Requested Go model not selected");
    }
    emit({ sessionID, type: "session" });
    abortCheck(signal);

    const baseline = await client.message.list({ sessionID }, req);
    if (!baseline || !Array.isArray(baseline.data)) throw new Fail("OpenCode request failed");
    const baseAssistant = new Set();
    const baseIdle = new Set();
    for (const item of baseline.data) {
      if (!item || typeof item.id !== "string") continue;
      if (item.type === "assistant") baseAssistant.add(item.id);
      else if (item.type === "idle") baseIdle.add(item.id);
    }

    abortCheck(signal);
    const inbox = await client.session.prompt({ sessionID, text: task }, req);
    armed = true;
    const promptAt = num(inbox?.time?.created) ?? Date.now();
    const emitted = new Set();
    const seenIdle = new Set();
    let sawAssistant = false;
    let failed = false;
    let stopped = false;
    let outcome;
    let finished = false;
    const started = Date.now();

    const processMessages = (messages) => {
      const ordered = [...messages].sort((a, b) => (num(a?.time?.created) ?? 0) - (num(b?.time?.created) ?? 0));
      for (const message of ordered) {
        if (!message || typeof message !== "object" || typeof message.id !== "string") continue;
        const created = num(message.time?.created);
        if (message.type === "assistant") {
          if (emitted.has(message.id) || baseAssistant.has(message.id)) continue;
          if (created !== undefined && created < promptAt) continue;
          if (message.finish === undefined && message.time?.completed === undefined) continue;
          emitted.add(message.id);
          sawAssistant = true;
          const result = emitAssistant(emit, sessionID, message);
          failed ||= result.failed;
          stopped ||= result.stopped;
        } else if (message.type === "idle") {
          if (baseIdle.has(message.id) || seenIdle.has(message.id)) continue;
          if (created !== undefined && created < promptAt) continue;
          seenIdle.add(message.id);
          outcome = typeof message.outcome === "string" ? message.outcome : "unknown";
          finished = true;
        }
      }
    };

    const checkPending = async () => {
      if (typeof client?.permission?.request?.list === "function") {
        const permissions = await client.permission.request.list({}, req);
        const list = Array.isArray(permissions?.data) ? permissions.data : Array.isArray(permissions) ? permissions : [];
        if (list.some((item) => item && item.sessionID === sessionID)) {
          throw new Fail("Approval required");
        }
      }
      if (client?.session?.form && typeof client.session.form.list === "function") {
        const forms = await client.session.form.list({ sessionID }, req);
        if (Array.isArray(forms) ? forms.length > 0 : Array.isArray(forms?.data) && forms.data.length > 0) {
          throw new Fail("User input required");
        }
      }
    };

    while (!finished) {
      abortCheck(signal);
      if (Date.now() - started > timeoutMs) throw new Fail("OpenCode timed out");
      const listed = await client.message.list({ sessionID }, req);
      if (!listed || !Array.isArray(listed.data)) throw new Fail("OpenCode request failed");
      processMessages(listed.data);
      if (finished) break;
      await checkPending();
      abortCheck(signal);
      if (!finished && sawAssistant && typeof client.session.get === "function") {
        const info = await client.session.get({ sessionID }, req);
        const idleAt = num(info?.time?.idle);
        if (typeof info?.outcome === "string" && info.outcome && idleAt !== undefined && idleAt >= promptAt) {
          const final = await client.message.list({ sessionID }, req);
          if (!final || !Array.isArray(final.data)) throw new Fail("OpenCode request failed");
          processMessages(final.data);
          if (!finished) {
            outcome = info.outcome;
            finished = true;
          }
        }
      }
      if (!finished) await wait(pollMs, signal);
    }
    completed = true;

    if (outcome === "interrupted") {
      emit({ sessionID, type: "error", error: "OpenCode execution interrupted" });
      return 1;
    }
    if (outcome === "failed" || failed) {
      emit({ sessionID, type: "error", error: "OpenCode execution failed" });
      return 1;
    }
    if (!sawAssistant) {
      emit({ sessionID, type: "error", error: "OpenCode returned no response" });
      return 1;
    }
    if (!stopped) {
      emit({ sessionID, type: "error", error: "OpenCode did not complete" });
      return 1;
    }
    return 0;
  } catch (err) {
    const failure = safeFail(err, signal);
    if (armed && !completed && sessionID && client) await stopSession(client, sessionID);
    const event = { type: "error", error: failure.message };
    if (sessionID) event.sessionID = sessionID;
    emit(event);
    return failure.code || 1;
  }
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;

if (isMain) {
  const abort = new AbortController();
  let interrupted = false;
  const onSigint = () => {
    if (interrupted) process.exit(130);
    interrupted = true;
    abort.abort();
  };
  process.on("SIGINT", onSigint);
  const code = await run(process.argv.slice(2), { signal: abort.signal });
  process.off("SIGINT", onSigint);
  process.exitCode = interrupted && code === 0 ? 130 : code;
}
