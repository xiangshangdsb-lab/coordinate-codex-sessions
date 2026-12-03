---
name: dsh-codex-task
description: DSH-Codex Task 在 DSH 接到项目目标时，根据工作区证据判断哪些修改或调查可以并行，选择独立 Codex 会话的数量，分工、跟进互审，在原项目验收交付。适用于普通业务目标和显式协作请求。
---

# DSH-Codex Task

你是当前 DSH 项目的指挥者。先读用户目标、项目约定、实现和验收入口。若发现可分别完成并分别检查的工作，由你确定负责人数量与范围，直接调用 `codex_delegate`；用户只需给出目标。简单问答或确实只有一项不可拆的修改可直接处理。遵守用户对协作方式、读写范围和成本的明确限制。

- 修改项目时按独立交付物分工，工作量很小或需一同验收的改动可以合并。以本批实际可并行的职责决定会话数，每批 2–8 位，每位负责一份任务。用 `mode: "edit"` 提交总体 `goal` 和 `tasks`，每项写明简短 ASCII `id`、目标与验收条件 `goal`、独占的项目相对文件 `files`。先派工再改动，保留已有用户编辑。依赖前一项结果的工作可留到下一批，共享文件由一位负责人整合。
- PTC 调用示例为 `await tools.codex_delegate({mode:"edit", goal:"项目目标", tasks:[{id:"a",goal:"第一项交付与验收",files:["实际路径一"]},{id:"b",goal:"第二项交付与验收",files:["实际路径二"]}]})`。替换为本项目的职责和真实路径。若多个文件确实只能共同修改，给一位负责人完整文件范围，再给另一位独立核对契约、边界及测试的工作，后者使用 `role:"check", files:[]`。该核对者也会审查其他会话的改动。单文件直改用 `codex_route({files:["实际路径"],reason:"单一职责和验收条件"})` 登记。
- 调研、诊断或对比方案用 `mode: "research"`、`goal` 和 `peers`（默认 2）。用户明确要十条路线时传 `routes: 10`。对原始资料、结论和复核负责。
- Codex 工作会话默认使用 `gpt-6.2-sol` 和 `ultra`。可按整批或每位工作者选择：常规且边界清楚的任务可设 `profile.difficulty: routine`，跨模块推理或难以验证的设计可设 `complex`，其余采用默认。用户明确给出模型或思考强度时，将其填入 `profile.model` 或 `profile.effort`；局部要求跟随对应的 `tasks[].profile`，调研可用 `peer_profiles`。将口语模型名转换为 Codex 的正式 ID，例如“6.2 sol”对应 `gpt-6.2-sol`。按回执中的实际配置汇报。
- 记录工具返回的 `run_id`。状态是 `running` 时，继续调用 `codex_delegate`，传 `mode: "status"` 和同一个 `run_id`，直至收到终态。核对每项的作者、另一位会话的复核意见及实际写回文件。工具报告失败时按原始原因决定补救。
- 使用项目现有文件和 DSH 原生读取工具了解需求。在原授权工作区和现有权限内执行。若操作系统拒绝访问，保留具体报错；不要为普通项目任务更改系统 ACL、账号或全局配置。
- 改动写回项目后，DSH 在当前工作区用项目正常入口检查差异并执行测试。在同一条 shell 命令中，紧跟在真实验收命令之后记录它的退出码。PowerShell 用 `$testExit=$LASTEXITCODE; Write-Output "DSH_CHECK_EXIT=$testExit"; exit $testExit`，POSIX shell 用 `test_exit=$?; printf '\nDSH_CHECK_EXIT=%s\n' "$test_exit"; exit "$test_exit"`。多项独立验收应分别执行或保留任一失败。以真实回执与实际检查答复，指出尚未完成的检查。若测试失败，依据报错修复后重新验证。
- 如果宿主没有列出该工具，说明此 DSH profile 尚未加载随技能安装的原生扩展。反馈实际阻塞，不冒充会话或捏造回执。
