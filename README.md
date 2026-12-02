# Codex 会话协同

在一个 Codex 聊天里给出目标，让多个独立会话分头调查、交换证据、互相复核，最后把结论带回当前聊天。适合同时探索几种解决方案、从不同角度排查故障，或让另一位会话独立检查关键结论。

例如，可以在项目聊天里直接说：

> 用 `$coordinate-codex-sessions` 帮我排查这个预约程序。一个会话核对需求和边界测试，另一个检查实现。双方交叉复核，确定原因后修好并跑完测试。

当前聊天会自动启动工作会话并跟进到交付。每位工作会话可以只读检查项目资料，提交结论、证据和修改建议。需要改代码时，由发起聊天把通过复核的方案应用到项目，再运行测试。

## 安装

需要已登录的 **Codex CLI**，且该版本支持 App Server 动态工具。脚本使用 Python 标准库，Windows 已做端到端验证。以下命令适用于 PowerShell 和首次安装。

```powershell
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skillsDir = Join-Path $codexRoot 'skills'
New-Item -ItemType Directory -Force -Path $skillsDir | Out-Null
git clone https://github.com/xiangshangdsb-lab/coordinate-codex-sessions.git (Join-Path $skillsDir 'coordinate-codex-sessions')
```

也可以直接下载安装包，将里面的 `coordinate-codex-sessions` 文件夹解压到 `$CODEX_HOME/skills`（默认是 `~/.codex/skills`）。安装后的入口是 `skills/coordinate-codex-sessions/SKILL.md`。在目标项目中打开新的 Codex 聊天，即可使用上面的提示词。[下载 v1.0.0 安装包](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.0.0/coordinate-codex-sessions.zip) · [版本说明](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/latest)

## 分工和复核怎样进行

1. **拆分目标。** 默认启动 2 个工作会话，可指定 2–8 个。每条路线有独立的交付物和验收条件。工作会话从共享任务板认领可执行的路线。
2. **让证据影响后续决定。** 例如 A 在分析性能，B 在核对服务合约。如果 B 发现考核指标是单次请求上限，A 就需要重新检查基于中位数得出的结论。有依赖的路线会等前置项通过复核再开工。
3. **由另一位会话验收。** 每条提交都交给其他会话检查。通过后又出现影响结论的新证据，会触发复核。证据冲突仍未解决时，报告会保留争议和阻塞原因。
4. **保留可复查的结果。** 每次运行有自己的目录。`report.md` 供人阅读，`result.json` 保存逐条证据与复核结果，`board.sqlite3` 保存任务和进度，可用于中断后续跑。

## 从命令行使用

在要分析的项目目录运行。这个例子会生成协作报告，适合直接在终端比较候选方案。

```powershell
$entry = Join-Path $codexRoot 'skills/coordinate-codex-sessions/scripts/auto.py'
python -X utf8 $entry --workspace . --peers 3 --routes 10 --goal '比较十条候选路线，列出每条的依据、适用条件和结论'
```

默认自动模式为本次任务创建独立工作会话。需要按已有分工执行、查看进度或恢复某次运行时，参见[自动运行说明](references/automatic.md)。需要让指定的已有聊天参与时，参见[已有会话通信与任务板](references/workflow.md)。

## 已验证的场景

| 场景 | Windows 本机实测 |
| --- | --- |
| 三个独立会话并行探索十条路线 | 一次调用完成，三方分别负责 1、3、6 条。十项结果均与独立预期相符，每项均由另一会话复核。该测试约用时 165 秒。 |
| 一方的发现改变另一方的选择 | A 最初按中位数选中 `cache-first`。B 查到合约把 100 ms 限制用于每次请求，A 据此排除峰值 128 ms 的候选，改选峰值 97 ms 的 `streaming`。 |
| 从调查到实际修复 | 两位工作会话交叉核对预约截止日的定义和实现，发起聊天修改边界判断。原有测试从 1 项失败变为 3/3 通过。 |

该版本通过 37 项自动化回归和另行执行的 6 项命令行生命周期检查，覆盖并发认领、交叉复核、恢复、文件读取边界和历史结果识别。
