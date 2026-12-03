你好 欢迎你使用我的第一个skill 我认为它还算不错 
# Codex 会话协同

这个仓库维护两个可分别安装的版本。

| 版本 | 在哪里给目标 | 谁负责交付 | 安装包 |
| --- | --- | --- | --- |
| **第一版 · Codex 多会话协同** | 当前 Codex 聊天 | 当前聊天启动独立 Codex 会话，交换证据、交叉复核，并整合成果 | [V1 独立安装包](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/v1.1.0/dist/v1.1.0/coordinate-codex-sessions.zip) |
| **第二版 · DSH 指挥 Codex** | DeepSeek Harness 的项目聊天 | DSH 检查项目，自主分工和选择会话数量，跟进互审、写回和测试 | [V2 独立安装包](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/v2.1.0/dist/v2.1.0/coordinate-codex-sessions.zip) |

两版的新工作会话默认使用 **`gpt-6.2-sol / ultra`**。用户可以指定模型或思考强度，也可以让指挥方按难度选择。在同一批任务中可给不同工作会话分配不同配置。

在 DSH 的项目聊天里说这样一句就能开工。

> 请把预约系统修到符合现行营业规则，达到可以交付的状态。

DSH 先读项目规则和实现。发现多项可以分别完成、分别验收的工作时，它自行决定如何分工、启动几个会话，并调用原生工具 `codex_delegate`。每个工作会话有自己的持久化 Codex 会话 ID。各会话提交改动并交换复核，协调程序核对文件后写回，DSH 在原项目跑测试。简单问题可以由当前聊天直接处理。

## 安装

两版都需要 Python 和已登录、支持 App Server 动态工具的 Codex CLI。

- **第一版**：将 V1 安装包内的 `coordinate-codex-sessions` 目录解压到 `$CODEX_HOME/skills`（默认 `~/.codex/skills`）。在 Codex 聊天中用 `$coordinate-codex-sessions` 发起协作。
- **第二版**：安装并配置 DeepSeek Harness 后，解压 V2 安装包，在解压出的技能目录运行 `python -X utf8 scripts/install_dsh.py`。随后在 DSH 里选择项目，说出业务目标。

需要从同一份源码安装时，也可以在 PowerShell 执行下列命令。克隆仓库完成第一版安装，最后一行另外安装第二版。

```powershell
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skillsDir = Join-Path $codexRoot 'skills'
New-Item -ItemType Directory -Force -Path $skillsDir | Out-Null
$skill = Join-Path $skillsDir 'coordinate-codex-sessions'
git clone https://github.com/xiangshangdsb-lab/coordinate-codex-sessions.git $skill
python -X utf8 (Join-Path $skill 'scripts/install_dsh.py')
```

从旧版升级时可使用对应的新安装包，或在已有的源码克隆中执行 `git pull --ff-only`。第二版升级后再运行 DSH 安装器，以更新桌面聊天的派工规则和工具。[第一版更新说明](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v1.1.0) · [第二版更新说明](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v2.1.0)

### 不打开聊天窗口也能派工

在目标项目目录里运行。只给一个自然语言目标，DSH 会自行调用工作会话。命令返回 DSH 答复和可追溯到每个会话的本地回执。

```powershell
python -X utf8 (Join-Path $skill 'scripts/dsh_headless.py') --workspace . --goal '把预约系统修到符合当前营业规则，达到可以交付的状态。'
```

这个入口支持已有 DSH 账户登录和当前 headless 配置的模型。修改模式适用于能分成互不重叠文件的工作，支持普通 UTF-8 文本，单文件上限 2 MiB，文件系统需支持硬链接。原生工具绑定到 DSH 聊天的工作目录。只读会话可发起研究。完整参数、回执位置及中断处理见 [DSH 使用说明](references/dsh.md)。

## 分工和复核怎样进行

1. **拆分目标。** DSH 开发模式按可独立验收的职责决定每批的 2–8 位负责人，每位负责互不重叠的一组文件。只读调研模式默认使用两个工作会话，从共享任务板认领可执行的路线。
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
| 第二版 · 普通 DSH Desktop 聊天，只给一个业务目标 | 用户只要求修好快递柜到件通知。DSH 自行分出收件人、柜格、取件码、保管期限四项，启动四个独立 Codex 会话，查询原任务两次并收到写回回执。每项有另一会话批准。原项目 7 项测试从 4 项失败变为全部通过，额外 70 组命令行输入逐项匹配预期。 |
| 第一版 · 单独解压 Codex 版运行 | 两个独立工作会话交叉核算库存，得出北仓可用 27 件、南仓 25 件的结果，选出能一次交付 26 件的北仓。 |
| 工作会话模型和思考强度 | 三个真实 Codex 会话分别按默认值使用 Sol/ultra、按常规难度使用 Sol/medium、按显式设置使用 Astra/high；持久化回合记录与回执一致。 |
| DSH 指挥两位 Codex 修改同一个项目 | 一条中文请求。两位独立会话分别修复住宿上限、入住截止时间，互审后写回。DSH 在原项目运行原有 4 项测试，2 项失败变为全部通过。独立验收核对了源文件哈希、Git 索引、HEAD 和未跟踪草稿。 |
| DSH 指挥两位 Codex 做只读决策 | 一条请求核对预约人数和可用席位。两方交叉核算，早场 43 席、晚场 49 席，为 46 人的预约选择晚场。 |
| 三个独立会话并行探索十条路线 | 一次调用完成，三方分别负责 1、3、6 条。十项结果均与独立预期相符，每项均由另一会话复核。该测试约用时 165 秒。 |
| 一方的发现改变另一方的选择 | A 最初按中位数选中 `cache-first`。B 查到合约把 100 ms 限制用于每次请求，A 据此排除峰值 128 ms 的候选，改选峰值 97 ms 的 `streaming`。 |
| 从调查到实际修复 | 两位工作会话交叉核对预约截止日的定义和实现，发起聊天修改边界判断。原有测试从 1 项失败变为 3/3 通过。 |

仓库中提供 31 项 Python 测试和 5 项 DSH 原生工具测试，覆盖分工选择、模型设置、原文匹配、复核拒绝、并发改动、中断恢复、安装和会话回执。可在仓库根目录运行 `python -m unittest discover -s tests -v` 和 `node --test tests/test_dsh_native.cjs`。原协作引擎另有 37 项回归和 6 项命令行生命周期检查。桌面盲测使用 Windows 的 DSH Desktop（PTC 模式），其他自动入口也分别通过实际任务验证。
