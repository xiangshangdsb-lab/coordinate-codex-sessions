"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const path = require("node:path");
const plugin = require("../integrations/dsh/index.cjs");
const routing = require("../integrations/dsh/project-routing.cjs");
const editRouting = require("../integrations/dsh/edit-routing.cjs");

test("root native and PTC project edits require a scoped decision for each user goal", () => {
  let tool, guard;
  const user = (seq, text = "Fix invoices") => ({seq, type: "user/message", data: {source: {kind: "user"}, content: [{type:"text",text}]}});
  const events = [{type:"turn/start"}, user(1)];
  const session = { header: {cwd: __dirname}, snapshotEvents: () => events };
  const exec = { agent: { session }, name: "edit", arguments: {file_path: "ledger.py"} };
  editRouting.apply({tools: {register(t) {tool=t;}, guard(fn) {guard=fn;}},
                     workingDirectory: {get: () => __dirname}});
  assert.match(guard(exec), /codex_delegate/);
  assert.match(guard({...exec, parent: {name:"run_code"}}), /codex_delegate/);
  assert.equal(guard({...exec, name:"pwsh"}), undefined);
  assert.equal(guard({...exec, name:"codex_delegate", arguments: {mode:"status"}}), undefined);
  assert.match(guard(exec), /codex_delegate/);
  for (const args of [undefined, {}, {files:[]}, {reason:"One field"}, {reason:"",files:["one"]}])
    assert.throws(() => tool.execute(args, exec), /tools\.codex_delegate\(\{mode:"edit".*tools\.codex_route\(\{reason:/);
  assert.throws(() => tool.execute({files:["a.py","b.py","c.py","d.py"],
    reason:"All enforce a shared product goal using one integration test"}, exec), /Several files.*role:"check"/);
  assert.throws(() => tool.execute({files:["a.py","b.py"],reason:"One service",solo_quote:"Fix invoices"}, exec), /solo quote/);
  assert.equal(tool.execute({files:["ledger.py"], reason:"One rounding expression"}, exec).status, "direct");
  assert.equal(guard(exec), undefined);
  assert.match(guard({...exec, name:"write", arguments: {file_path:"shipping.py"}}), /codex_delegate/);
  assert.throws(() => tool.execute({files:["shipping.py"], reason:"Another rule"}, exec), /different direct file/);
  assert.throws(() => tool.execute({files:["shipping.py"], reason:"Solo", solo_quote:"work alone"}, exec), /quote/);
  assert.throws(() => tool.execute({files:["ledger.py","test_ledger.py"], reason:"The invariant needs its regression"}, exec),
    /Several files.*role:"check"/);
  events.push(user(2));
  assert.match(guard(exec), /codex_delegate/);
  for (const input of ["这次不要派工", "请不要使用独立 Codex 会话", "Please work solo", "sin delegar"]) {
    events.push(user(events.length + 1, input));
    assert.equal(tool.execute({files:["ledger.py","shipping.py"], reason:"User preference", solo_quote:input}, exec).status, "direct");
    assert.equal(guard(exec), undefined);
  }
  events.push(user(events.length + 1, "Do not work alone; delegate!"));
  assert.throws(() => tool.execute({files:["ledger.py","shipping.py"],reason:"Shared",solo_quote:"work alone"}, exec), /solo quote/);
  events.push({type:"turn/start"});
  assert.equal(guard(exec), undefined);
  session.header.parentSession = "parent";
  assert.equal(guard(exec), undefined);
});

test("routing is assembled for concrete root project chats, including ordinary goals", () => {
  let section;
  routing.apply({ systemPrompt: { section: value => { section = value; } } });
  const render = header => section.text({ agent: { session: { header } } });
  assert.match(render({ cwd: __dirname }), /codex_delegate/);
  assert.equal(render({ cwd: __dirname, parentSession: "parent" }), "");
  assert.equal(render({ cwd: path.parse(__dirname).root }), "");
  assert.equal(render({ cwd: "." }), "");
  assert.equal(section.text({}), "");
});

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
