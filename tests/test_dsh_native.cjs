"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const path = require("node:path");
const fs = require("node:fs/promises");
const os = require("node:os");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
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
  const prompt = render({ cwd: __dirname });
  for (const key of ["codex_delegate", "codex_route", "read_files", "run_id", "request_id",
                     "phase", "route_counts", "truncated_fields", "result_file",
                     "DSH_CHECK_RECEIPT", "verification=process_exit"]) {
    assert.ok(prompt.includes(key), "Missing project instruction for " + key);
  }
  assert.equal(render({ cwd: __dirname, parentSession: "parent" }), "");
  assert.equal(render({ cwd: path.parse(__dirname).root }), "");
  assert.equal(render({ cwd: "." }), "");
  assert.equal(section.text({}), "");
});

function registered(mode, cwd, config, id = "session-test") {
  let tool;
  const session = { id, header: { cwd } };
  plugin.apply({
    tools: { register: definition => { tool = definition; } },
    sandboxPolicy: { resolve({ session: caller }) {
      assert.equal(caller, session);
      return { mode, workspaceRoot: cwd };
    } }
  }, config || {});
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

test("the owning DSH chat can retrieve and answer a pending server request", async () => {
  const { createHash, randomUUID } = require("node:crypto");
  const runs = await fs.mkdtemp(path.join(os.tmpdir(), "dsh-peer-request-"));
  const prior = process.env.COORDINATE_RUNS_ROOT;
  process.env.COORDINATE_RUNS_ROOT = runs;
  let owner;
  try {
    const python = process.env.PYTHON || (process.platform === "win32" ? "python.exe" : "python3");
    const call = registered("workspace-write", __dirname, { python });
    const workspace = await fs.realpath(__dirname);
    const scope = createHash("sha256").update("session-test").digest("hex").slice(0, 24);
    const run_id = randomUUID();
    const request_id = randomUUID().replaceAll("-", "");
    const directory = path.join(runs, scope, run_id);
    const interactions = path.join(directory, "interactions");
    await fs.mkdir(interactions, { recursive: true });
    await fs.writeFile(path.join(directory, "receipt.json"), JSON.stringify({
      workspace, mode: "research", status: "running", run_id
    }));
    owner = spawn(python, ["-u", "-c", [
      "from auto import run_lock", "from pathlib import Path", "import sys",
      "with run_lock(Path(sys.argv[1])):", "    print('ready')", "    sys.stdin.read()"
    ].join("\n"), directory], { cwd: path.resolve(__dirname, "../scripts") });
    assert.match(String((await once(owner.stdout, "data"))[0]), /ready/);
    const request = { id: request_id, method: "mcpServer/elicitation/request",
      params: { mode: "form", serverName: "fixture" } };
    await fs.writeFile(path.join(interactions, request_id + ".request.json"), JSON.stringify(request));
    const status = await call({ mode: "status", run_id });
    assert.deepEqual(status.requests, [request]);
    const response = { action: "decline", content: null };
    const another = registered("workspace-write", __dirname, { python }, "different-chat");
    assert.equal((await another({ mode: "respond", run_id, request_id, response })).status, "failed");
    assert.equal((await call({ mode: "respond", run_id, request_id, response })).status, "submitted");
    assert.deepEqual(JSON.parse(await fs.readFile(path.join(interactions, request_id + ".response.json"), "utf8")), response);
    assert.equal((await call({ mode: "respond", run_id, request_id, response })).status, "failed");
  } finally {
    if (owner && owner.exitCode === null) {
      owner.stdin.end();
      await once(owner, "close");
    }
    if (prior === undefined) delete process.env.COORDINATE_RUNS_ROOT;
    else process.env.COORDINATE_RUNS_ROOT = prior;
    await fs.rm(runs, { recursive: true, force: true });
  }
});

test("a conflicting read scope can be corrected without leaving a failed worker run", async () => {
  const runs = await fs.mkdtemp(path.join(os.tmpdir(), "dsh-scope-"));
  const prior = process.env.COORDINATE_RUNS_ROOT;
  process.env.COORDINATE_RUNS_ROOT = runs;
  try {
    // An unresolvable executable keeps even an unexpected launch offline.
    const call = registered("danger-full-access", __dirname, { python: path.join(runs, "missing") });
    const request = read => ({ mode: "edit", goal: "Fix pickup", tasks: [
      { id: "bands", goal: "Check sizes", files: ["bands.py"], read_files: [read] },
      { id: "labels", goal: "Format IDs", files: ["src/labels.py"] },
    ] });
    for (const path of ["src/labels.py", "SRC/Labels.py", "src", "src/labels.py/input", "bands.py"]) {
      await assert.rejects(call(request(path)), /read_files.*writ/i);
      assert.deepEqual(await fs.readdir(runs), []);
    }
    // Similar names are distinct. The real failure after admission must stay visible.
    const result = await call(request("src/labels.py.txt"));
    assert.equal(result.status, "failed");
    assert.ok(result.run_id);
    assert.equal((await fs.readdir(runs)).length, 1);
  } finally {
    if (prior === undefined) delete process.env.COORDINATE_RUNS_ROOT;
    else process.env.COORDINATE_RUNS_ROOT = prior;
    await fs.rm(runs, { recursive: true, force: true });
  }
});

test("model settings cannot be silently dropped when constructing a native request", async () => {
  const runs = await fs.mkdtemp(path.join(os.tmpdir(), "dsh-profile-"));
  const prior = process.env.COORDINATE_RUNS_ROOT;
  process.env.COORDINATE_RUNS_ROOT = runs;
  try {
    // A test that fails must also be unable to start a real worker.
    const call = registered("workspace-write", __dirname, {python: path.join(runs, "unavailable")});
    for (const mode of ["research", "edit"]) {
      for (const field of ["model", "effort", "difficulty", "reasoning_effort", "model_reasoning_effort"]) {
        await assert.rejects(call({ mode, goal: "Plan", [field]: "custom" }), /profile\./);
      }
    }
    assert.deepEqual(await fs.readdir(runs), []);
  } finally {
    if (prior === undefined) delete process.env.COORDINATE_RUNS_ROOT;
    else process.env.COORDINATE_RUNS_ROOT = prior;
    await fs.rm(runs, { recursive: true, force: true });
  }
});
