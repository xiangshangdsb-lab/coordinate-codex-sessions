"use strict";

const path = require("node:path");

const delegateExample = 'Call e.g. return await tools.codex_delegate({mode:"edit",goal:"overall user goal",tasks:[{id:"first",goal:"first outcome and checks",files:["first.py"]},{id:"second",goal:"second outcome and checks",files:["second.py"]}]}) with the real goal, assignments and paths. For tightly coupled files give them ONE owner and add {id:"verify",role:"check",goal:"independently verify the contract",files:[]} as the other task.';
const directExample = 'For a genuine one-file goal use e.g. return await tools.codex_route({reason:"specific one-file outcome",files:["actual.py"]}).';
const chooseRoute = "Choose how to deliver the whole goal before editing. " + delegateExample + " " + directExample;

// The normal direct allowance is one file. A larger solo scope requires a literal
// instruction from the human, not a conclusion inferred from the implementation.
const explicitSolo = [
  /(?:不要|不用|不许|不得|禁止|无需|别|勿)(?:再|再行)?(?:让DSH|让你)?(?:指挥|调用|启动|创建|使用|用|开|进行)?(?:任何|多个|独立|其他|其它|新的)?(?:Codex(?:会话|代理)?|子(?:会话|代理|智能体)|多(?:会话|人)协作|派工|分工|委派|外派)/iu,
  /(?:请|由你|你)(?:这次)?(?:独自|单独)(?:完成|工作|处理|修复|实现)/u,
  /\b(?:(?:do not|don't|don’t|never)\s+(?:delegate|(?:use|start|spawn|call)\s+(?:(?:any|other|independent|codex)\s+)*(?:agents?|workers?|sessions?))|without\s+(?:delegation|delegating|(?:using\s+)?(?:any\s+)?(?:agents?|workers?))|(?:work|implement)\s+(?:solo|alone)|no\s+(?:delegation|subagents?))\b/iu,
  /(?:no (?:delegues|uses (?:otros )?agentes)|sin (?:delegar|agentes)|ne (?:délègue|déléguez) pas|sans délégation|nicht delegieren|ohne (?:Delegation|andere Agenten)|委任しないで|委譲せず|エージェントを使わず|위임하지 마)/iu
];

function hasSoloRequest(input, quote) {
  if (typeof quote !== "string" || !quote.trim() || !input.includes(quote)) return false;
  const compact = quote.replace(/\s+/gu, "");
  if (!explicitSolo.some(pattern => pattern.test(quote) || pattern.test(compact))) return false;
  const clause = input.split(/[。！？!?；;\n]/u).find(part => part.includes(quote.replace(/[。！？!?；;]+$/u, "")));
  return !!clause && !/(?:不要|禁止|别|不必)(?:你)?(?:独自|单独)|\b(?:don't|do not|don't want you to|never)\s+(?:work|implement)\s+(?:alone|solo)\b/iu.test(clause);
}

function projectTurn(exec) {
  const session = exec.agent?.session;
  const cwd = session?.header?.cwd;
  if (!cwd || session.header.parentSession || !path.isAbsolute(cwd) || path.resolve(cwd) === path.parse(cwd).root)
    return null;
  const events = session.snapshotEvents();
  for (let i = events.length - 1; i >= 0; --i) {
    const event = events[i];
    if (event?.type === "turn/start") break;
    if (event?.type === "user/message" && event.data.source?.kind === "user") {
      const input = event.data.content.filter(c => c.type === "text").map(c => c.text).join("\n");
      return { session, cwd: path.resolve(cwd), seq: event.seq, input };
    }
  }
  return null;
}

function projectFile(root, cwd, file) {
  if (typeof file !== "string" || !file.trim()) return null;
  const relative = path.relative(root, path.resolve(cwd, file));
  if (!relative || relative === ".." || relative.startsWith(".." + path.sep) || path.isAbsolute(relative)) return null;
  return process.platform === "win32" ? relative.toLowerCase() : relative;
}

function apply(ctx) {
  const decisions = new WeakMap();
  ctx.tools.register({
    name: "codex_route",
    description: "Authorize exactly one direct project file per user goal. For two or more files use codex_delegate in edit mode. For a tightly coupled implementation give all files to one owner and assign the other worker role=check, files=[]. An explicit user instruction prohibiting delegation can authorize a wider direct scope.",
    parameters: {
      type: "object", additionalProperties: false, required: ["reason", "files"],
      properties: {
        reason: { type: "string", description: "The acceptance criterion for this one-file change." },
        files: { type: "array", minItems: 1, maxItems: 64, items: { type: "string" },
          description: "One actual project-relative file. Additional files require an explicitly quoted human opt-out." },
        solo_quote: { type: "string", description: "Only for an explicit user request for solo work: its exact words from the current user message." }
      }
    },
    output: { schema: { type: "object", additionalProperties: true },
      render: (_args, value) => [{ type: "text", text: JSON.stringify(value) }] },
    execute(args, exec) {
      const turn = projectTurn(exec);
      if (!turn) throw new Error("An active, user-directed root project turn is required.");
      if (!args || typeof args.reason !== "string" || !args.reason.trim() || !Array.isArray(args.files)
          || args.files.length < 1 || args.files.length > 64)
        throw new Error(chooseRoute);
      let solo = false;
      if (args.solo_quote !== undefined) {
        if (!hasSoloRequest(turn.input, args.solo_quote))
          throw new Error("The solo quote must explicitly request no delegation in this user's own words. " + delegateExample);
        solo = true;
      }
      const files = args.files.map(file => projectFile(turn.cwd, turn.cwd, file));
      if (files.some(file => file === null) || new Set(files).size !== files.length)
        throw new Error("Declare distinct file paths inside this project. " + directExample);
      if (!solo && files.length !== 1) throw new Error("Several files require independent Codex workers. " + delegateExample);
      const prior = decisions.get(turn.session);
      if (!solo && prior?.seq === turn.seq && files.some(file => !prior.files.has(file))) {
        throw new Error("The goal already has a different direct file. " + delegateExample);
      }
      decisions.set(turn.session, { seq: turn.seq, files: new Set(files) });
      return { status: "direct", files, reason: args.reason };
    }
  });
  ctx.tools.guard(exec => {
    if (exec.name !== "edit" && exec.name !== "write") return;
    const turn = projectTurn(exec);
    if (!turn) return;
    const file = projectFile(turn.cwd, ctx.workingDirectory.get(turn.session), exec.arguments?.file_path);
    if (!file) return;
    const decision = decisions.get(turn.session);
    if (decision?.seq !== turn.seq || !decision.files.has(file)) return chooseRoute;
  });
}

module.exports = { name: "coordinate-codex-edit-routing", inject: ["tools", "workingDirectory"], apply };
