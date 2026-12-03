你好 欢迎你使用我的第一个skill 我认为它还算不错 
# Codex 会话协同

把项目目标交给 **DeepSeek Harness（DSH）**。DSH 会读取项目、把工作分给 2–8 个独立的 Codex 会话、收回改动，并在项目里运行验收。你可以离开电脑，派工、等待、互审和回报都由 DSH 完成。也可以直接从 Codex 聊天发起多路线调查。

在 DSH 的项目聊天里说这样一句就能开工。

> 帮我指挥两个独立 Codex 会话修好预约系统。一个处理住宿天数，另一个处理入住时间。按项目里的规则改，互相复核，保留我正在改的文件，最后跑现有测试告诉我结果。

DSH 使用原生工具 `codex_delegate`。每个工作会话有自己的持久化 Codex 会话 ID。修改模式下，会话分别编写精确到文件和原文的改动，再交换复核。协调程序在写回前检查文件内容，DSH 随后运行项目测试。调研模式下，多个会话认领路线、交换证据，并对彼此的发现提出复核意见。

## 安装

需要 Python、已登录且支持 App Server 动态工具的 Codex CLI。要用 DSH 指挥，还需已配置模型的 DeepSeek Harness。Windows 上已验收完整流程。首次安装可在 PowerShell 执行以下命令。

```powershell
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skillsDir = Join-Path $codexRoot 'skills'
New-Item -ItemType Directory -Force -Path $skillsDir | Out-Null
$skill = Join-Path $skillsDir 'coordinate-codex-sessions'
git clone https://github.com/xiangshangdsb-lab/coordinate-codex-sessions.git $skill
python -X utf8 (Join-Path $skill 'scripts/install_dsh.py')
```

安装器会把 DSH 技能和原生工具登记到当前用户的 DSH Desktop 配置。也可将 ZIP 中的技能目录解压到上述位置，然后执行最后一行。只使用 Codex 聊天时，克隆或解压即可。[下载 v2.0.0 安装包](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/v2.0.0/dist/v2.0.0/coordinate-codex-sessions.zip) · [版本说明](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v2.0.0)

### 不打开聊天窗口也能派工

在目标项目目录里运行。只给一个自然语言目标，DSH 会自行调用工作会话。命令返回 DSH 答复和可追溯到每个会话的本地回执。

```powershell
python -X utf8 (Join-Path $skill 'scripts/dsh_headless.py') --workspace . --goal '指挥两个独立 Codex 会话分别修复住宿天数和入住时间的边界，交叉复核，再运行现有测试。'
```

这个入口支持已有 DSH 账户登录和当前 headless 配置的模型。修改模式适用于能分成互不重叠文件的工作，支持普通 UTF-8 文本，单文件上限 2 MiB，文件系统需支持硬链接。原生工具绑定到 DSH 聊天的工作目录。只读会话可发起研究。完整参数、回执位置及中断处理见 [DSH 使用说明](references/dsh.md)。

## 分工和复核怎样进行

1. **拆分目标。** 默认启动 2 个工作会话，可指定 2–8 个。每条路线有独立的交付物和验收条件。工作会话从共享任务板认领可执行的路线。
2. **让证据影响后续决定。** 例如 A 在分析性能，B 在核对服务合约。如果 B 发现考核指标是单次请求上限，A 就需要重新检查基于中位数得出的结论。有依赖的路线会等前置项通过复核再开工。
3. **由另一位会话验收。** 每条提交都交给其他会话检查。通过后又出现影响结论的新证据，会触发复核。证据冲突仍未解决时，报告会保留争议和阻塞原因。
4. **保留可复查的结果。** 每次运行有自己的目录。`report.md` 供人阅读，`result.json` 保存逐条证据与复核结果，`board.sqlite3` 保存任务和进度，可用于中断后续跑。

## 直接从 Codex 使用

在 Codex 里可以直接说「用 `$coordinate-codex-sessions` 分十条路线调查这个问题」。从终端运行下例也能生成协作报告。

```powershell
$entry = Join-Path $codexRoot 'skills/coordinate-codex-sessions/scripts/auto.py'
python -X utf8 $entry --workspace . --peers 3 --routes 10 --goal '比较十条候选路线，列出每条的依据、适用条件和结论'
```

默认自动模式为本次任务创建独立工作会话。需要按已有分工执行、查看进度或恢复某次运行时，参见[自动运行说明](references/automatic.md)。需要让指定的已有聊天参与时，参见[已有会话通信与任务板](references/workflow.md)。

## 已验证的场景

| 场景 | Windows 本机实测 |
| --- | --- |
| DSH 指挥两位 Codex 修改同一个项目 | 一条中文请求。两位独立会话分别修复住宿上限、入住截止时间，互审后写回。DSH 在原项目运行原有 4 项测试，2 项失败变为全部通过。独立验收核对了源文件哈希、Git 索引、HEAD 和未跟踪草稿。 |
| DSH 指挥两位 Codex 做只读决策 | 一条请求核对预约人数和可用席位。两方交叉核算，早场 43 席、晚场 49 席，为 46 人的预约选择晚场。 |
| 三个独立会话并行探索十条路线 | 一次调用完成，三方分别负责 1、3、6 条。十项结果均与独立预期相符，每项均由另一会话复核。该测试约用时 165 秒。 |
| 一方的发现改变另一方的选择 | A 最初按中位数选中 `cache-first`。B 查到合约把 100 ms 限制用于每次请求，A 据此排除峰值 128 ms 的候选，改选峰值 97 ms 的 `streaming`。 |
| 从调查到实际修复 | 两位工作会话交叉核对预约截止日的定义和实现，发起聊天修改边界判断。原有测试从 1 项失败变为 3/3 通过。 |

仓库中提供 23 项 Python 测试和 3 项 DSH 原生工具测试，覆盖原文匹配、复核拒绝、并发改动、中断恢复、安装和会话回执校验。可在仓库根目录运行 `python -m unittest discover -s tests -v` 和 `node --test tests/test_dsh_native.cjs`。第一版协作引擎另有 37 项回归和 6 项命令行生命周期检查。上述 DSH 端到端结果来自 Windows 的真实 headless 入口。运行中的 DSH Desktop 也已验证加载了原生工具。
