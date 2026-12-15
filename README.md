# Codex Team 与 DSH-Codex Task

给出一个项目目标，多个独立 Codex 会话分工推进、交叉复核，由发起方整合并在原项目测试。仓库提供两个独立安装包，分别由 Codex 主聊天和 DeepSeek Harness 发起协作。

本分支提供 [Codex Team v1.5.9 候选包](dist/v1.5.9/codex-team.zip) 和 [DSH-Codex Task v2.2.9 候选包](dist/v2.2.9/dsh-codex-task.zip)。V1 在关闭连接前保存已通过互审的事务，中断后可用 `--status` 区分待写入、写入中和已提交。确认原进程已退出，再用 `--resume` 继续。完整事务保存前的中断仍需交接。[恢复方法](references/development.md#启动与恢复)

需要让新建 V1 组员在测试时使用较低思考强度，可传 `--effort low` 或在计划顶层写 `{"profile":{"effort":"low"}}`。参数放错层级或传入空值时，启动器会在派工前报错。该设置只作用于本次分工。

当前正式版本为 **Codex Team v1.5.8** 和 **DSH-Codex Task v2.2.8**。如果编辑器删除了刚写入的文件，恢复和回滚都会保留现场。调研续跑会沿整条依赖链核对复核结果。Windows 上的 Codex Team 还会分别报告一次性测试的后台清理和桌面侧栏核验结果。[更新记录与 SHA-256](CHANGELOG.md)

| 版本 | 在哪里给目标 | 谁负责交付 | 安装包 |
| --- | --- | --- | --- |
| **第一版 · Codex Team** | 当前 Codex 聊天 | 主聊天拆分开发目标，独立 Codex 会话分别编写改动、交叉复核，主聊天在原项目测试交付 | [下载 v1.5.8 ZIP](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.5.8/codex-team.zip) · [更新说明](CHANGELOG.md) |
| **第二版 · DSH-Codex Task** | DeepSeek Harness 的项目聊天 | DSH 检查项目，自主分工和选择会话数量，跟进互审、写回和测试 | [下载 v2.2.8 ZIP](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.8/dsh-codex-task.zip) · [更新说明](CHANGELOG.md) |

**Codex Team V1** 新建的子主会话默认使用 `gpt-6.3-astra / ultra`。可以单独指定每位组员的模型和思考强度。宿主不支持所需组合时会报错，旧调研续跑沿用原档位。**DSH-Codex Task V2** 保持 `gpt-6.2-sol / ultra`，其 `routine` 档仍用 `gpt-6.2-sol / medium`。

安装第一版后，在目标项目打开新的 Codex 聊天，可以直接说出这样的业务目标。

> 请把预约系统修到符合现行营业规则，达到可以交付的状态。

也可以用第一版的中文关键词 **「子主会话」** 明确要求协作。例如「子主会话，按现行营业规则修好预约系统并跑完测试」。如果当前聊天已经说清目标，单独发「子主会话」也可以。

Codex Team 的主聊天担任研发组长，按职责给组员命名，例如「收款核算」和「交接报表」。组长和组员可按需并行启动原生子智能体。组员使用同一 Codex 配置目录和项目下可用的宿主能力，原生助手的权限、数量和嵌套深度由宿主决定。每位组员在分配到的草稿目录完成编辑和试验。组长汇报独立组员时，可使用开发回执中实际观察到的根会话 ID 生成链接。[原生委派与交接](references/development.md#原生委派)

第一版的 Codex 主聊天先读需求、源码和测试。存在多项可以分别验收的实现职责时，它把目标、文件归属及验收条件交给 `develop.py`，启动 2–8 个独立 Codex 根会话。每位负责人提交具体改动，由另一会话检查。全部通过后，程序核对文件基线并写回，主聊天在原项目运行测试。单项小改和纯问答可以直接处理。[第一版开发分工说明](references/development.md)

第二版也可以使用同样的业务目标，或通过 `/dsh-codex-task` 显式调用。在 DSH 的项目聊天中，DSH 负责分工，使用原生工具 `codex_delegate` 启动工作会话、跟进回执、执行项目测试。[第二版使用说明](references/dsh.md)

## 安装

两版都需要 Python 和已登录、支持 App Server 动态工具的 Codex CLI。推荐使用 Python 3.11 或更新版本。Windows 桌面测试的侧栏核验还需要当前用户可访问的 Codex Desktop 和系统辅助功能接口。

- **第一版**　解压 V1 安装包，在解压出的技能目录运行 `python -X utf8 scripts/install_codex.py`。安装器将运行文件放入 `$CODEX_HOME/skills/coordinate-codex-sessions`（默认 `~/.codex/skills/coordinate-codex-sessions`），并在当前生效的用户级 Codex 指引中登记自动分工规则。新开的 Codex 主聊天会读取该规则。在已有技能目录内运行安装器可恢复分工规则，要求安装清单完整且文件与基线一致。
- **第二版**　安装并配置 DeepSeek Harness 后，解压 V2 安装包，在解压出的技能目录运行 `python -X utf8 scripts/install_dsh.py`。随后在 DSH 里选择项目，说出业务目标。

从源码安装时，克隆仓库并进入源码目录，再执行所需版本的安装命令。

```powershell
git clone https://github.com/xiangshangdsb-lab/coordinate-codex-sessions.git
cd coordinate-codex-sessions
# 第一版
python -X utf8 scripts/install_codex.py
# 要使用第二版时执行
python -X utf8 scripts/install_dsh.py
```

升级时请把新包解压到已安装目录以外，再运行新包中的安装器。若曾在旧版 V1 的已安装目录里改过文件并原地重装过，请先备份这些改动。旧清单可能已把改动记作原始内容。通过源码安装的用户可先执行 `git pull --ff-only`，再运行对应的安装命令。安装遇到并发修改时保留该修改。若中断后安装器报告遗留操作记录，按提示的路径核对目标、备份和阶段，再继续安装。第一版可用 `python -X utf8 scripts/install_codex.py --remove-routing` 关闭自动派工。已有技能仍可通过 `$codex-team` 显式调用。

### 不打开聊天窗口也能派工

在目标项目目录里运行。这个入口用于验证真实派工，需要 DSH 调用 `codex_delegate` 并返回可核对的工作会话回执。单文件直改或无需派工时，请使用普通 DSH 项目聊天。

```powershell
$dshRoot = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $HOME '.dsh' }
$entry = Join-Path $dshRoot 'skills/coordinate-codex-sessions/scripts/dsh_headless.py'
python -X utf8 $entry --workspace . --goal '把预约系统修到符合当前营业规则，达到可以交付的状态。'
```

这个入口支持已有 DSH 账户登录和当前 headless 配置的模型。修改模式适用于能分成互不重叠文件的工作，支持普通 UTF-8 文本，单文件上限 2 MiB，文件系统需支持硬链接。原生工具绑定到 DSH 聊天的工作目录。只读会话可发起研究。完整参数、回执位置及中断处理见 [DSH 使用说明](references/dsh.md)。

安装器遇到并发修改或中断会报告恢复日志，路径含 `operations.jsonl`。请保留日志和它列出的原件，先核对本地改动。POSIX 上的升级和部分删除操作会把原件留在安装目录旁的私有恢复目录中（名称含 `-install-pending-recovery-`）。跨盘时原件可能保留在原位置。详见[写回与恢复](references/development.md#无人值守时怎样判断是否交付)。

## 分工和复核怎样进行

1. **拆分目标。** 开发模式由第一版的 Codex 主聊天或第二版的 DSH 按可独立验收的职责决定每批的 2–8 位负责人，每位作者负责互不重叠的一组文件。只读调研模式默认使用两个工作会话，从共享任务板认领可执行的路线。
2. **让证据影响后续决定。** 例如 A 在分析性能，B 在核对服务合约。如果 B 发现考核指标是单次请求上限，A 就需要重新检查基于中位数得出的结论。有依赖的路线会等前置项通过复核再开工。
3. **由另一位会话验收。** 开发批准绑定当前候选和 `read_files` 登记的关键依赖。调研在证据变化后重新核验；正式退回的路线需要新版本和独立批准。证据冲突仍未解决时，报告保留争议和阻塞原因。
4. **保留可复查的结果。** 第一版的开发运行保存 `plan.json`、逐轮提案、复核意见以及含会话 ID 和文件哈希的 `result.json`。只读调查另有 `report.md` 和保存任务进度的 `board.sqlite3`。

## 直接从 Codex 使用

第一版开发分工支持普通 UTF-8 文本文件，单文件最多 2 MiB，文件系统需支持硬链接。按执行和轮审职责给每位工作者配置 `tasks[].profile`。困难或重要的职责分别可用 `{"difficulty":"complex"}` 或 `{"difficulty":"important"}`。整批适用同一设置时可用计划顶层 `profile`。开发回执记录经核对的独立根会话模型和思考强度。[开发模式与运行回执](references/development.md)

只读调研可以直接说「用 `$codex-team` 分十条路线调查这个问题」。在要分析的项目目录运行下例也能生成协作报告。

```powershell
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$entry = Join-Path $codexRoot 'skills/coordinate-codex-sessions/scripts/auto.py'
python -X utf8 $entry --workspace . --peers 3 --routes 10 --goal '比较十条候选路线，列出每条的依据、适用条件和结论'
```

默认自动模式为本次任务创建独立工作会话。计划中可用 `peers[].profile` 逐人配置，`--goal` 模式对应 `--peer-profiles`。查看配置示例、进度和续跑方式，参见[自动运行说明](references/automatic.md)。需要让指定的已有聊天参与时，参见[已有会话通信与任务板](references/workflow.md)。

### 调研续跑与一次性测试收尾

规划和综合阶段会复用已验证的完成记录。历史状态仍是进行中但宿主确认进程已停止时，在原总时限和尝试次数内纠正。回合仍在运行或存活状态未知时，继续等待或在预算耗尽后退出。宿主明确报告回合失败或中断时保留同批有效答复，并报告该轮失败。

一次性宿主验收按本轮登记的会话及已核验的原生后代从叶节点开始清理。仅用 CLI 做验收时，`test_cleanup.py run --cli-only` 会为本轮创建独立的 Codex 目录。该目录从未观测到 Desktop catalog 时，回执可将这项检查记为不适用。会话归属、置顶、状态、父子关系、日志和写锁仍须核验。原先存在的 catalog 消失、无法读取、结构不受支持或缺少置顶状态证据时，清理保持待处理。用原回执执行 `finish` 可重试收尾，复用原测试退出码。

在支持的 Windows Desktop 中，一次性测试会话的标题带有本轮登记的 UUID 标记。后台清除后，工具只对已核实的测试条目调用原生归档控件，并复查当前侧栏。`cleanup.status` 表示后台结果，`recents.status` 表示侧栏结果。`unverified` 表示没有足够的界面证据。正常协作不触发这套流程。[一次性宿主测试收尾说明](references/test-cleanup.md)

## 版本验证

本仓库使用 GitHub Actions 检查 Windows 和 Linux 上的离线测试。各版安装与升级检查范围见[变更记录](CHANGELOG.md)。下面保留各历史版本的 Windows 记录。

| 场景 | Windows 本机实测 |
| --- | --- |
| 第一版 v1.5.9 候选包 · 连续中断 | 在 Windows 上从 ZIP 启动两个独立组员，作者与交叉复核回合均核实为 `gpt-6.3-astra / low`。测试程序在互审完成后、第二个文件写入前分别强制退出。冷恢复只写入剩下的文件，再次恢复未增加回合或替换文件。项目测试穷举 2,073,600 组起止时间和 1,440 个时长输入。此项覆盖进程中断，未模拟断电。 |
| 第一版 v1.5.8 · 桌面分工 | 会议室项目由主聊天拆成空档计算和中文播报，独立组员相互复核。原项目 10 项测试和 5,000 组随机对照通过。默认配置和显式选档分别核验为 `gpt-6.3-astra / ultra`。 |
| 第一版 v1.5.8 · 中断交接 | 包裹计费项目仅给一条业务目标，测试夹具另行指定回执入口。客户端重启打断了互审。主聊天复用两名原组员和原提案，交接补齐复核后写回，8 项测试通过。该次启动器随客户端退出，未产生完整封存回执。组长另行核对结果和会话归属，完成归档与删除。 |
| 第一版 v1.5.8 · 原生委派 | 已观察到两层原生派生、根会话冷恢复、技能读取、联网搜索及 GitHub 插件调用。测试机上的 Windows 沙箱报告需要更新，部分终端调用经正常批准后完成。Node REPL MCP 内核未成功启动。 |
| 第一版 v1.5.8 · Windows 收尾 | 独立批次可自动清理并复查已挂载侧栏。已结束的桌面主聊天仍被占用时，由组长核对身份、通过桌面归档并复查原回执。两次后台调研的业务检查正常，均未观测到桌面长标题投影，单独的长标题断言未通过。前台项目另观测到 98 个字符的标题按前 79 个字符加省略号显示。 |
| 第一版 v1.5.0 · 开发与权限 | 两个独立组员交叉批准，项目测试从 2 项失败变为 2 项通过。同内容的依赖替换在冷恢复时被识别。根会话与两层原生助手实际执行终端读写，配置的 MCP 在根会话、孙助手和冷续接中成功返回。 |
| 第二版 v2.2.0 · 验收退出码 | Windows PowerShell 实测中，外层退出码为 1，验收回执保留实际测试进程退出码 7。 |
| 第一版 v1.4.3 · 规划与综合续跑 | 实际中断规划和综合回合后，App Server 将历史回合记为 `interrupted`。两个阶段各自完成一次纠正，再连线时均复用已完成的结果。`inProgress` 同时带 `live: false` 的组合由离线回归覆盖。 |
| 第一版 v1.4.3 · 独立 CLI 一次性验收 | 实际启动根会话和两层原生助手，按孙会话、子会话、根会话的顺序删除。重复 `finish` 沿用测试结果，发起零次删除。另一个未登记的会话在自动收尾中得到保留。 |
| 第一版 · 在全新 Codex CLI 主聊天里只给一个开发目标 | 用户只要求完成电影节放映值班单。Codex 主聊天自行调用第一版，4 个独立根会话并行实现节目修订、拷贝选择、放映计时和影厅冲突，四项均经另一会话批准。原项目 9 项测试从 6 项失败变为全部通过，独立验收另通过 72 组事先冻结的命令行样例。没有使用原生子代理或 DSH。 |
| 第二版 · 普通 DSH Desktop 聊天，只给一个业务目标 | 用户只要求修好快递柜到件通知。DSH 自行分出收件人、柜格、取件码、保管期限四项，启动四个独立 Codex 会话，查询原任务两次并收到写回回执。每项有另一会话批准。原项目 7 项测试从 4 项失败变为全部通过，额外 70 组命令行输入逐项匹配预期。 |
| 第一版 · 单独解压 Codex 版运行 | 两个独立工作会话交叉核算库存，得出北仓可用 27 件、南仓 25 件的结果，选出能一次交付 26 件的北仓。 |
| 工作会话模型和思考强度（旧档位实测） | 三个真实 Codex 会话分别按默认值使用 Sol/ultra、按当时的常规档使用 Sol/medium、按显式设置使用 Astra/high；持久化回合记录与回执一致。 |
| DSH 指挥两位 Codex 修改同一个项目 | 一条中文请求。两位独立会话分别修复住宿上限、入住截止时间，互审后写回。DSH 在原项目运行原有 4 项测试，2 项失败变为全部通过。独立验收核对了源文件哈希、Git 索引、HEAD 和未跟踪草稿。 |
| DSH 指挥两位 Codex 做只读决策 | 一条请求核对预约人数和可用席位。两方交叉核算，早场 43 席、晚场 49 席，为 46 人的预约选择晚场。 |
| 三个独立会话并行探索十条路线 | 一次调用完成，三方分别负责 1、3、6 条。十项结果均与独立预期相符，每项均由另一会话复核。该测试约用时 165 秒。 |
| 一方的发现改变另一方的选择 | A 最初按中位数选中 `cache-first`。B 查到合约把 100 ms 限制用于每次请求，A 据此排除峰值 128 ms 的候选，改选峰值 97 ms 的 `streaming`。 |
| 从调查到实际修复 | 两位工作会话交叉核对预约截止日的定义和实现，发起聊天修改边界判断。原有测试从 1 项失败变为 3/3 通过。 |

仓库的 Python 测试覆盖分工、模型设置、文件写回、复核拒绝、中断恢复、安装及会话回执。可在仓库根目录运行 `python -m unittest discover -s tests -v`。第二版的原生工具测试可用 `node --test tests/test_dsh_native.cjs tests/test_abort.cjs` 运行。
