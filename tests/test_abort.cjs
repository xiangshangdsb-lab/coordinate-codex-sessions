"use strict";

// Verify cancellation and handoff around the first bridge call.
// The bridge is an in-memory event emitter. No worker processes are started.
const assert = require("node:assert/strict");
const childProcess = require("node:child_process");
const { EventEmitter } = require("node:events");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { PassThrough } = require("node:stream");
const test = require("node:test");

async function dispatch(t, cancelled, stopAfterStart = false) {
  const project = await fs.mkdtemp(path.join(os.tmpdir(), "dsh-abort-test-"));
  const previous = process.env.COORDINATE_RUNS_ROOT;
  const pluginPath = require.resolve(path.resolve(__dirname, "../integrations/dsh/index.cjs"));
  const originalModule = require.cache[pluginPath];
  t.after(async () => {
    if (previous === undefined) delete process.env.COORDINATE_RUNS_ROOT;
    else process.env.COORDINATE_RUNS_ROOT = previous;
    if (originalModule) require.cache[pluginPath] = originalModule;
    else delete require.cache[pluginPath];
    await fs.rm(project, { recursive: true, force: true });
  });
  process.env.COORDINATE_RUNS_ROOT = path.join(project, "runs");
  const launch = t.mock.method(childProcess, "spawn", () => {
    const child = new EventEmitter();
    child.stdin = new PassThrough();
    child.stdout = new PassThrough();
    if (stopAfterStart) queueMicrotask(() => controller.abort());
    setImmediate(() => {
      child.stdout.end(JSON.stringify({ status: "completed" }));
      child.emit("close", 0);
    });
    return child;
  });
  // The plugin captures spawn at module load time.
  delete require.cache[pluginPath];
  const plugin = require(pluginPath);
  let tool;
  plugin.apply({
    tools: { register(definition) { tool = definition; } },
    sandboxPolicy: { resolve: () => ({ workspaceRoot: project, mode: "read-only" }) },
  }, { python: path.join(project, "unused-fake-bridge") });
  const controller = new AbortController();
  const session = { id: "offline-session", header: { cwd: project } };
  if (cancelled) controller.abort();
  let status;
  try {
    const result = await tool.execute(
      { mode: "research", goal: "Compare two invoice rules" },
      { agent: { session }, signal: controller.signal }
    );
    if (stopAfterStart) {
      assert.match(result.run_id, /^[a-f0-9-]{36}$/);
      assert.equal(result.wait_cancelled, true);
      const args = launch.mock.calls[0].arguments[1];
      assert.equal(path.basename(args[args.indexOf("--run-dir") + 1]), result.run_id);
    }
    status = result.status;
  } catch (error) {
    if (!cancelled || error.name !== "AbortError") throw error;
    status = "aborted";
  }
  return { status, starts: launch.mock.callCount() };
}

test("ordinary DSH request starts exactly one bridge", async (t) => {
  assert.deepEqual(await dispatch(t, false), { status: "completed", starts: 1 });
});

test("D04 a request cancelled before dispatch starts no bridge", async (t) => {
  const outcome = await dispatch(t, true);
  assert.equal(outcome.starts, 0, "An already-cancelled request must not start work");
});

test("D04 cancelling a wait returns the running task ID", async (t) => {
  assert.deepEqual(await dispatch(t, false, true), { status: "running", starts: 1 });
});
