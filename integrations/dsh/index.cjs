"use strict";

const { spawn } = require("node:child_process");
const { randomUUID, createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { setTimeout: sleep } = require("node:timers/promises");

const bridge = path.join(__dirname, "..", "..", "scripts", "dsh_bridge.py");
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const profile = {
  type: "object", additionalProperties: false,
  description: "Defaults to gpt-6.2-sol / ultra. Use difficulty for automatic selection, or supply the user's model and/or effort as overrides.",
  properties: {
    difficulty: { type: "string", enum: ["routine", "standard", "complex"] },
    model: { type: "string", description: "Exact Codex catalog ID requested by the user." },
    effort: { type: "string", description: "Explicit reasoning effort supported by that model." }
  }
};
const parameters = {
  type: "object", additionalProperties: false, required: ["mode"],
  properties: {
    mode: { type: "string", enum: ["edit", "research", "status", "respond"] },
    goal: { type: "string", description: "The user's overall goal and acceptance criteria." },
    profile,
    peer_profiles: { type: "array", minItems: 2, maxItems: 8, items: profile,
      description: "Optional per-peer settings for a research wave, in peer order." },
    tasks: {
      type: "array", minItems: 2, maxItems: 8,
      description: "Prefer separate authors for independently testable changes with stable interfaces, even with a shared README or tests. Follow AGENTS.md and CLAUDE.md and relay relevant constraints in goals. Both are protected and excluded from files and read_files.",
      items: {
        type: "object", additionalProperties: false, required: ["id", "goal", "files"],
        properties: {
          id: { type: "string", description: "Short ASCII task identifier." },
          goal: { type: "string", description: "One independent implementation task." },
          role: { type: "string", enum: ["edit", "check"],
            description: "Default edit. For an inseparable implementation, give an independent contract/checks assignment to another worker with role=check and files=[]." },
          profile,
          files: { type: "array", items: { type: "string" },
            description: "Explicit project-relative UTF-8 text files this worker owns. Use disjoint lists." },
          read_files: { type: "array", maxItems: 32, items: { type: "string" },
            description: "Critical project-relative read-only inputs whose current contents the review depends on. They cannot be writable files in this wave." }
        }
      }
    },
    peers: { type: "integer", minimum: 2, maximum: 8 },
    routes: { type: "integer", minimum: 1, maximum: 128 },
    run_id: { type: "string", description: "Identifier from a previous call to this tool in this chat." },
    request_id: { type: "string", description: "Exact pending request ID from status." },
    response: { type: "object", additionalProperties: true,
      description: "Codex protocol response for that request, carrying the answer or approval from the user." }
  }
};

// Reject overlapping inputs before allocating a run ID. The Python bridge
// remains authoritative for path validation, Unicode case folding and binding.
function checkEditScope(tasks) {
  if (!Array.isArray(tasks) || tasks.length < 2 || tasks.length > 8)
    throw new Error("Assign 2–8 independent tasks.");
  const writes = [];
  const reads = [];
  const overlaps = input => writes.some(file =>
    input === file || input.startsWith(file + "/") || file.startsWith(input + "/"));
  const paths = list => {
    if (!Array.isArray(list) || list.length > 32 ||
        list.some(x => typeof x !== "string" || !x || x.length > 2048))
      throw new Error("Use up to 32 relative paths per files or read_files list.");
    if (list.some(file => /(?:^|[\\/])(?:AGENTS|CLAUDE)\.md(?:[\\/]|$)/i.test(file)))
      throw new Error("Protected project instructions AGENTS.md and CLAUDE.md cannot be listed in files or read_files. " +
        "Follow them and pass relevant constraints in task goals.");
    return list.map(file => file.toLowerCase());
  };
  for (const task of tasks) {
    const owned = paths(task?.files);
    if (task.role === "check" ? owned.length : !owned.length)
      throw new Error("An author needs writable files. A check role must have files=[].");
    for (const file of owned) {
      if (overlaps(file)) throw new Error("Overlapping write assignment. Give each file one owner.");
      writes.push(file);
    }
    reads.push(...paths(task.read_files === undefined ? [] : task.read_files));
  }
  if (!writes.length) throw new Error("An edit requires an author. Use research for read-only work.");
  for (const input of reads) {
    if (overlaps(input))
      throw new Error("read_files overlaps a write assignment. Keep only unchanged inputs there. " +
        "Review the other proposals in this wave or schedule dependent changes in a later wave.");
  }
}

function launch(python, codex, workspace, directory, request, requestId) {
  const args = ["-X", "utf8", bridge, "--workspace", workspace, "--run-dir", directory];
  if (requestId) args.push("--respond", requestId);
  else if (!request) args.push("--status");
  const env = codex ? { ...process.env, COORDINATE_CODEX_BIN: codex } : process.env;
  const child = spawn(python, args, { cwd: workspace, env, shell: false, windowsHide: true,
    stdio: ["pipe", "pipe", "ignore"] });
  let output = "";
  child.stdout.setEncoding("utf8");
  child.stdout.on("data", chunk => { output = (output + chunk).slice(-4194304); });
  child.stdin.on("error", () => {}); // close/error supplies the actionable process result.
  child.stdin.end(request ? JSON.stringify(request) : "");
  return new Promise(resolve => {
    child.once("error", error => resolve({ status: "failed", message: error.message }));
    child.once("close", code => {
      try {
        const receipt = JSON.parse(output.trim());
        if (!receipt || typeof receipt.status !== "string") throw new Error("missing status");
        resolve(receipt);
      } catch {
        resolve({ status: "failed", message: "Codex bridge exited without a receipt (exit " + code + ")." });
      }
    });
  });
}

async function waitBriefly(job, signal) {
  const timer = new AbortController();
  const stop = () => timer.abort();
  signal?.addEventListener("abort", stop, { once: true });
  try {
    signal?.throwIfAborted();
    return await Promise.race([job, sleep(12000, undefined, { signal: timer.signal }).then(() => null)]);
  } finally {
    timer.abort();
    signal?.removeEventListener("abort", stop);
  }
}

function renderReceipt(_args, result) {
  // DSH headless bounds each event string to 8 KiB, not 8,192 characters.
  // Keep the applied run identifiable without parsing broken JSON. The actual
  // work receipt, its approvals and any pending interactions stay untouched.
  const text = value => [{ type: "text", text: value }];
  const full = JSON.stringify(result);
  if (result?.status !== "applied" || result.mode !== "edit" || result.requests?.length ||
      Buffer.byteLength(full) <= 8192) return text(full);

  const clipped = new Set(result.truncated_fields || []);
  const view = { ...result, changed_file_count: result.changed_file_count ?? result.changed_files?.length };
  const preview = () => JSON.stringify({ ...view, truncated_fields: [...clipped] });
  view.evidence = Object.fromEntries(Object.entries(result.evidence || {}).map(([task, row]) =>
    [task, { approved: row.approved, round: row.round, author_thread_id: row.author_thread_id,
      reviewer_thread_id: row.reviewer_thread_id }]));
  clipped.add("evidence");
  let output = preview();
  for (const field of ["changed_files", "workers", "workspace", "evidence", "result_file"]) {
    if (Buffer.byteLength(output) <= 8192) break;
    if (!(field in view)) continue;
    delete view[field];
    clipped.add(field);
    output = preview();
  }
  return text(output);
}

function apply(ctx, config) {
  const jobs = new Map();
  const runRoot = process.env.COORDINATE_RUNS_ROOT || path.join(
    process.env.CODEX_HOME || path.join(os.homedir(), ".codex"), "coordination-runs", "dsh");
  const python = config?.python || (process.platform === "win32" ? "python.exe" : "python3");
  const codex = config?.codex;
  ctx.tools.register({
    name: "codex_delegate",
    description: "Delegate to independent Codex sessions. Use edit with 2–8 disjoint file assignments or research with a goal. Poll status with run_id and relay pending requests in the main chat. Use respond with the same run_id, request_id and the user's answer or approval. Then verify the deliverable with project tests.",
    parameters,
    output: { schema: { type: "object", additionalProperties: true }, render: renderReceipt },
    async execute(args, exec) {
      exec.signal?.throwIfAborted();
      const session = exec.agent?.session;
      if (!session?.header?.cwd || !session.id) throw new Error("A DSH project chat is required.");
      const policy = ctx.sandboxPolicy.resolve({ session });
      const workspace = await fs.realpath(policy.workspaceRoot);
      exec.signal?.throwIfAborted();
      if (workspace === path.parse(workspace).root) throw new Error("Open the specific project as the DSH workspace.");
      const scope = createHash("sha256").update(String(session.id)).digest("hex").slice(0, 24);
      const parent = path.resolve(runRoot, scope);
      let runId, directory, job;
      if (args.mode === "status" || args.mode === "respond") {
        runId = args.run_id;
        if (typeof runId !== "string" || !uuid.test(runId)) throw new Error("Invalid run_id.");
        directory = path.join(parent, runId);
        if (args.mode === "respond") {
          if (!/^[0-9a-f]{32}$/.test(args.request_id ?? "") || !args.response ||
              typeof args.response !== "object" || Array.isArray(args.response) ||
              Buffer.byteLength(JSON.stringify(args.response)) > 256 * 1024)
            throw new Error("Provide the pending request ID and an answer object within 256 KiB.");
          return { ...await launch(python, codex, workspace, directory, args.response, args.request_id), run_id: runId };
        }
        job = jobs.get(directory);
        if (job) {
          try {
            await fs.access(path.join(directory, "receipt.json"));
          } catch (error) {
            if (error.code !== "ENOENT") throw error;
            return { status: "running", run_id: runId };
          }
        }
        const current = await launch(python, codex, workspace, directory, null);
        if (!job || current.status !== "running" || current.requests?.length)
          return { ...current, run_id: runId };
      } else {
        if (args.mode !== "research" && args.mode !== "edit") throw new Error("Unknown delegation mode.");
        if (args.mode === "edit" && !["workspace-write", "danger-full-access"].includes(policy.mode))
          throw new Error("The DSH session is read-only. Choose research for analysis.");
        if (typeof args.goal !== "string" || !args.goal.trim()) throw new Error("A goal is required.");
        // Programmatic callers can invoke execute without the host's schema check.
        for (const key of ["model", "effort", "difficulty", "reasoning_effort", "model_reasoning_effort"]) {
          if (Object.prototype.hasOwnProperty.call(args, key)) {
            const field = key.endsWith("_effort") ? "effort" : key;
            throw new Error("Misplaced " + key + ". Use profile." + field + ".");
          }
        }
        const request = args.mode === "edit"
          ? { mode: "edit", goal: args.goal, tasks: args.tasks }
          : { mode: "research", goal: args.goal, peers: args.peers ?? args.peer_profiles?.length ?? 2,
              ...(args.routes != null ? {routes: args.routes} : {}),
              ...(args.peer_profiles ? {peer_profiles: args.peer_profiles} : {}) };
        if (args.profile !== undefined) request.profile = args.profile;
        request.host_mode = policy.mode;
        if (Buffer.byteLength(JSON.stringify(request)) > 256 * 1024) throw new Error("Request exceeds 256 KiB.");
        if (request.mode === "edit") checkEditScope(request.tasks);
        await fs.mkdir(parent, { recursive: true, mode: 0o700 });
        exec.signal?.throwIfAborted();
        runId = randomUUID();
        directory = path.join(parent, runId);
        job = launch(python, codex, workspace, directory, request);
        jobs.set(directory, job);
        job.then(() => jobs.delete(directory));
      }
      // Once launched, cancellation stops this wait, not the owned wave.
      // Return its ID even if the bridge has not yet written a receipt.
      let result;
      try {
        result = await waitBriefly(job, exec.signal);
      } catch (error) {
        if (!exec.signal?.aborted) throw error;
        return { status: "running", run_id: runId, wait_cancelled: true };
      }
      if (result) return { ...result, run_id: runId };
      try {
        await fs.access(path.join(directory, "receipt.json"));
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
        if (jobs.has(directory)) return { status: "running", run_id: runId };
      }
      const current = await launch(python, codex, workspace, directory, null);
      return { ...current, run_id: runId };
    }
  });
}

module.exports = { name: "coordinate-codex-sessions", inject: ["tools", "sandboxPolicy"], apply };
