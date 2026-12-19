import { OpenCode } from "@opencode/client";
import { Service } from "@opencode/client/service";
import { pathToFileURL } from "node:url";

class Fail extends Error {
  constructor(message) {
    super(message);
    this.code = 1;
  }
}

const SAFE = {
  SessionNotFoundError: "Session not found",
  InvalidRequestError: "Invalid request",
  LocationNotFoundError: "Location not found",
  UnauthorizedError: "OpenCode service unauthorized",
  ForbiddenError: "OpenCode service refused request",
  ServiceUnavailableError: "OpenCode service unavailable",
};

function safeFail(err) {
  if (err instanceof Fail) return err;
  if (err && typeof err === "object") {
    if (err.name === "ClientError") {
      return new Fail(
        err.reason === "Transport"
          ? "OpenCode transport failed"
          : "OpenCode request failed"
      );
    }
    if (typeof err.name === "string" && typeof SAFE[err.name] === "string") {
      return new Fail(SAFE[err.name]);
    }
  }
  return new Fail("OpenCode request failed");
}

export async function setArchived(session, archived, options = {}) {
  const { discover = () => Service.discover(), make = OpenCode.make } = options;
  try {
    if (typeof session !== "string" || !session.trim()) {
      throw new Fail("Invalid session");
    }
    if (typeof archived !== "boolean") {
      throw new Fail("Invalid archived flag");
    }
    const sessionID = session.trim();
    const endpoint = await discover();
    if (!endpoint || typeof endpoint.url !== "string" || !endpoint.url) {
      throw new Fail("OpenCode service unavailable");
    }
    const headers = Service.headers(endpoint);
    const client = make(headers ? { baseUrl: endpoint.url, headers } : { baseUrl: endpoint.url });
    if (
      !client?.session ||
      typeof client.session.update !== "function" ||
      typeof client.session.get !== "function"
    ) {
      throw new Fail("OpenCode service unavailable");
    }
    await client.session.update({ sessionID, archived });
    const info = await client.session.get({ sessionID });
    if (!info || typeof info !== "object" || !info.time || typeof info.time !== "object") {
      throw new Fail("OpenCode request failed");
    }
    if (Boolean(info.time.archived) !== archived) {
      throw new Fail("Archive state not updated");
    }
    return { status: "success" };
  } catch (err) {
    return { status: "error", error: safeFail(err).message };
  }
}

export async function run(argv, options = {}) {
  if (!Array.isArray(argv) || argv.length !== 2) {
    return { status: "error", error: "Invalid arguments" };
  }
  const [session, flag] = argv;
  if (flag !== "true" && flag !== "false") {
    return { status: "error", error: "Invalid arguments" };
  }
  return setArchived(session, flag === "true", options);
}

const isMain = process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href;

if (isMain) {
  let result;
  try {
    result = await run(process.argv.slice(2));
  } catch {
    result = { status: "error", error: "OpenCode request failed" };
  }
  process.stdout.write(JSON.stringify(result) + "\n");
  process.exitCode = result.status === "success" ? 0 : 1;
}
