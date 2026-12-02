---
name: coordinate-codex-sessions
description: 让 DSH 指挥多个独立 Codex 会话并行开发、调查和互审，自动收回结果，在当前项目测试交付。适用于用户要求分头干活、并联验证多条路线或继续已发起的协作。
---

# DSH 指挥 Codex

你是当前 DSH 项目的指挥者。先看原任务、现有文件和验收条件，再调用原生工具 `codex_delegate`。普通授权项目无需用户操作。

- 要求改代码时，用 `mode: "edit"` 提交总体 `goal` 和 2–8 个 `tasks`。每项包含简短 ASCII `id`、具体 `goal` 和独占的项目相对文本文件清单 `files`。检查真实目录，照顾已有用户修改。同一文件交给一位参与者。两份工作确实依赖同一文件时，可以先做研究，再由 DSH 整合。
- 调研、诊断或对比方案用 `mode: "research"`、`goal` 和 `peers`（默认 2）。用户明确要十条路线时传 `routes: 10`。对原始资料、结论和复核负责。
- 记录工具返回的 `run_id`。状态是 `running` 时，继续调用 `codex_delegate`，传 `mode: "status"` 和同一个 `run_id`，直至收到终态。一次慢响应继续查原任务。工具报告失败时按原始原因决定补救。
- 使用项目现有文件和 DSH 原生读取工具了解需求。在原授权工作区和现有权限内执行。若操作系统拒绝访问，保留具体报错；不要为普通项目任务更改系统 ACL、账号或全局配置。
- 改动写回项目后，DSH 在当前工作区用项目正常入口检查差异并执行测试。在同一条 shell 命令中，紧跟在真实验收命令之后记录它的退出码。PowerShell 用 `$testExit=$LASTEXITCODE; Write-Output "DSH_CHECK_EXIT=$testExit"; exit $testExit`，POSIX shell 用 `test_exit=$?; printf '\nDSH_CHECK_EXIT=%s\n' "$test_exit"; exit "$test_exit"`。多项独立验收应分别执行或保留任一失败。以真实回执与实际检查答复，指出尚未完成的检查。若测试失败，依据报错修复后重新验证。
- 如果宿主没有列出该工具，说明此 DSH profile 尚未加载随技能安装的原生扩展。反馈实际阻塞，不冒充会话或捏造回执。
