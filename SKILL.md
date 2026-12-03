---
name: coordinate-codex-sessions
description: 从当前 Codex 聊天启动多个独立 Codex 会话，分头调查项目、交换证据、交叉复核并汇总。适合多路线探索、独立查证与已登记协作的续跑。
---

# Codex 会话协同

用户在当前聊天给出协作目标后，由当前聊天负责一直做到交付。默认运行 [auto.py](scripts/auto.py)。程序自行创建独立的工作会话、登记任务板、并行分工、安排交叉复核和汇总。把用户的约束、指定文件和验收条件带入目标。普通运行由当前聊天调用脚本，用户只需给出一次任务。

## 从当前聊天启动

1. 以用户项目为工作目录。把以下 PowerShell 中的目标替换为用户的实际请求并执行。选择了项目内安装时，用该技能的实际脚本路径。其他宿主可直接以参数数组运行 Python。

   ```powershell
   $root = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
   $entry = Join-Path $root 'skills/coordinate-codex-sessions/scripts/auto.py'
   python -X utf8 $entry --workspace . --goal '用户的协作目标及验收条件'
   ```

   默认启动两位工作会话。用户指定数量时传 `--peers 3` 或 `--routes 10` 等实际数字。当前聊天已清楚分工、任务依赖或指定交付物时，可以直接写一份本次运行的 JSON 计划并执行 `--plan 路径`。格式与恢复命令见[运行说明](references/automatic.md)。

   新会话默认使用 `gpt-6.2-sol / ultra`。按任务难度选择时，可以传 `--difficulty routine`、`standard` 或 `complex`。用户点名模型或思考强度时，通过 `--model`、`--effort` 或每位参与者的 `profile` 传递。

2. 脚本一启动便向 stderr 输出本轮的绝对目录。保留这条路径并持续等待进程。读 `--status 运行目录` 可查看路线计数。遇到中断或暂时的传输故障，检查原因，由当前聊天用 `--resume 运行目录` 接着运行。用户明确停工时遵守停工意图。

3. 运行结束读取返回的 `report_file` 和 `result_file`，核对具体结论、证据与未验证项。工作会话通过受限的只读工具核查资料，提交分析、实现建议或可应用的改动，另一个会话复核。若用户要求改代码、生成成品或执行测试，**当前聊天继续在原授权范围内应用改动、验证最终文件或正常入口，再交付**。项目代码较多时传入具体路径或相互独立的修改范围。单独运行命令行产生协作报告。

## 用户指定了某个已有聊天

当用户点名已有聊天、提供其 UUID，或要求加入正在运行的任务板时，保留指定对象和已有进度。使用宿主的准确聊天地址或共享 App Server 通知，检查目标的回执。可用入口与任务板操作见[已有会话工作流](references/workflow.md)。默认自动模式会自行创建工作会话；用户指定目标时，先核对现有会话的归属和可达性。
