---
name: coordinate-codex-sessions
description: 当前 Codex 主聊天接到项目开发目标后，按可独立验收的功能拆分任务，启动多个独立 Codex 会话编写改动、交叉复核，写回项目后运行测试。也支持并行调查、多路线比较及已有协作的续跑。
---

# Codex 会话协同

## 开发与修复

主聊天先检查项目约定、相关代码、已有修改和测试入口。可拆成多项独立实现时，由主聊天决定职责和人数，先运行 [develop.py](scripts/develop.py) 分派本轮工作，再整合通过互审的代码。用户给出业务目标就可以开工。用户明确要求单人处理或指定了协作范围时遵循其要求。已经被分配具体职责的工作会话直接执行自己的任务。

1. 把本轮拆成 2–8 个可验收的职责。每位作者独占一组项目相对路径，在各自的 `goal` 中写清产出、与其他模块的接口和通过条件。不同模块可以独立实现时分给不同作者；确实紧耦合的实现可由一位作者承担，另分配一个独立契约核查任务。
2. 由主聊天写出 UTF-8 JSON 计划，并运行 `python -X utf8 <技能目录>/scripts/develop.py --workspace <项目> --plan <计划文件>`。它为每位负责人创建持久化 Codex 根会话，安排作者分别提交具体改动，再把提案交给其他会话复核。记录运行目录，持续等到终态。计划示例、模型设置和恢复方式见[开发分工说明](references/development.md)。
3. 收到 `applied` 回执后，核对每位作者、复核人、实际改动和文件差异。在原项目运行测试和需要验证的真实入口，记录结果。若测试失败，结合失败输出安排修正并重测。向用户交付具体改动、测试结果和仍待解决的问题。

## 只读调查

需要比较多个方案、从不同角度查证或汇总证据时，用 [auto.py](scripts/auto.py)。

```powershell
$root = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$entry = Join-Path $root 'skills/coordinate-codex-sessions/scripts/auto.py'
python -X utf8 $entry --workspace . --goal '用户的调查目标及验收条件'
```

默认派两位工作会话。用户指定数量或路线时，可以传 `--peers`、`--routes`。持续等待到报告写好，读取结论、证据和限制。研究任务板、依赖和续跑方式见[自动运行说明](references/automatic.md)。

## 用户指定了某个已有聊天

当用户点名已有聊天、提供其 UUID，或要求加入正在运行的任务板时，保留指定对象和已有进度。使用宿主的准确聊天地址或共享 App Server 通知，检查目标的回执。可用入口与任务板操作见[已有会话工作流](references/workflow.md)。默认自动模式会自行创建工作会话；用户指定目标时，先核对现有会话的归属和可达性。
