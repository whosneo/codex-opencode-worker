import test from "node:test";
import assert from "node:assert/strict";
import { setArchived, run } from "./archive.mjs";

function clientFor(archived, options = {}) {
  const calls = [];
  const session = {
    update: async (input) => {
      calls.push(["update", input]);
      if (options.updateError) throw options.updateError;
    },
    get: async (input) => {
      calls.push(["get", input]);
      if (options.getError) throw options.getError;
      return { time: archived ? { archived: 123 } : {} };
    },
  };
  return { calls, make: () => ({ session }) };
}

test("archives and verifies through the SDK", async () => {
  const { calls, make } = clientFor(true);
  const result = await setArchived("ses_1", true, {
    discover: async () => ({ url: "http://localhost" }),
    make,
  });
  assert.deepEqual(result, { status: "success" });
  assert.deepEqual(calls, [
    ["update", { sessionID: "ses_1", archived: true }],
    ["get", { sessionID: "ses_1" }],
  ]);
});

test("unarchives and verifies through the SDK", async () => {
  const { calls, make } = clientFor(false);
  const result = await setArchived("ses_2", false, {
    discover: async () => ({ url: "http://localhost" }),
    make,
  });
  assert.deepEqual(result, { status: "success" });
  assert.deepEqual(calls[0], ["update", { sessionID: "ses_2", archived: false }]);
});

test("reports safe failure without credentials", async () => {
  const secret = "Basic dXNlcjpwYXNz";
  const error = Object.assign(new Error(`Authorization: ${secret}`), {
    name: "UnauthorizedError",
  });
  const { make } = clientFor(true, { updateError: error });
  const result = await run(["ses_1", "true"], {
    discover: async () => ({ url: "http://localhost" }),
    make,
  });
  assert.equal(result.status, "error");
  assert.doesNotMatch(JSON.stringify(result), new RegExp(secret));
});

test("rejects invalid arguments and failed verification", async () => {
  assert.equal((await run(["ses_1"])).status, "error");
  assert.equal((await run(["ses_1", "yes"])).status, "error");
  const { make } = clientFor(false);
  const result = await setArchived("ses_1", true, {
    discover: async () => ({ url: "http://localhost" }),
    make,
  });
  assert.equal(result.status, "error");
});
