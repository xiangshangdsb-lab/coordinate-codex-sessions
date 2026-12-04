"use strict";

const path = require("node:path");

const instruction = [
  "Project delivery with independent Codex workers",
  "When the user gives a project goal, take responsibility for decomposition, worker count and acceptance. Inspect the project's requirements, files and existing checks first. The user does not need to name the skill, request delegation or supply assignments.",
  "Before editing, decide which outcomes can be implemented and verified independently. When there are two or more disjoint file assignments, dispatch them through codex_delegate in edit mode before making the changes. This includes a group of individually small fixes. Set the number of tasks to the number of useful independent assignments (2–8 per wave), with one owner per writable file. Carry the actual goal and acceptance criteria into the assignments. For separate lines of investigation, use research mode with a suitable peer count.",
  "Honor the requested model and effort; otherwise the default is gpt-6.2-sol with ultra effort. Use a per-task difficulty profile where the task warrants one.",
  "Use the registered tool directly, or await tools.codex_delegate(...) inside run_code in PTC mode. Retain the returned run_id. While running, call status with that same run_id. Declare critical read-only review inputs in tasks[].read_files.",
  "After an applied result, use the normal shell tool in the project workspace and run each acceptance command directly with python -X utf8 '" + path.join(__dirname, "../../scripts/dsh_check.py") + "' -- EXECUTABLE ARG. Quote literal arguments with single quotes when needed. Read the DSH_CHECK_RECEIPT and use the exit of that process. Use one invocation per check without pipes, redirects, wrapper commands or handwritten exit markers. A missing receipt is unverified. On failure, follow the real result before reporting delivery.",
  "For ordinary questions answer directly. A direct edit requires codex_route and is limited to one project file per user goal unless the human explicitly requests solo work. If tightly coupled changes span multiple files, give them one implementation owner, then add a separate independent verification assignment with role=check and files=[]. The shared product, test suite or delivery goal is not a reason to group independent modules. Inspect and test with ordinary tools; do not use shell writes to sidestep peer review. Respect user constraints, current workspace permissions and read-only goals."
].join("\n");

function apply(ctx) {
  ctx.systemPrompt.section({
    name: "coordinate-codex-sessions:project-routing",
    order: 10100,
    interpolate: false,
    text(context) {
      const header = context.agent?.session?.header;
      if (!header?.cwd || header.parentSession) return "";
      if (!path.isAbsolute(header.cwd) || path.resolve(header.cwd) === path.parse(header.cwd).root) return "";
      return instruction;
    }
  });
}

module.exports = { name: "coordinate-codex-project-routing", inject: ["systemPrompt"], apply };
