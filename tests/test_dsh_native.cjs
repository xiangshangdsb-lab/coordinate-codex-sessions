"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const path = require("node:path");
const plugin = require("../integrations/dsh/index.cjs");

function registered(mode, cwd) {
  let tool;
  const session = { id: "session-test", header: { cwd } };
  plugin.apply({
    tools: { register: definition => { tool = definition; } },
    sandboxPolicy: { resolve({ session: caller }) {
      assert.equal(caller, session);
      return { mode, workspaceRoot: cwd };
    } }
  }, {});
  return args => tool.execute(args, { agent: { session } });
}

test("read-only DSH sessions cannot dispatch project edits", async () => {
  const call = registered("read-only", __dirname);
  await assert.rejects(call({ mode: "edit", goal: "edit" }), /read-only/);
});

test("status accepts an opaque run ID, and rejects path input", async () => {
  const call = registered("workspace-write", __dirname);
  for (const run_id of [undefined, "../another-workspace", "C:\\other"]) {
    await assert.rejects(call({ mode: "status", run_id }), /Invalid run_id/);
  }
});

test("drive and filesystem roots cannot become collaboration projects", async () => {
  const call = registered("workspace-write", path.parse(__dirname).root);
  await assert.rejects(call({ mode: "research", goal: "read" }), /specific project/);
});
