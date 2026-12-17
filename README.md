# Codex Team 与 DSH-Codex Task

只说一个开发目标，就能让多个独立 Codex 会话分工、互审并交付代码。组长先读项目和现有测试，明确交付物与验收条件，确认改动后在原项目跑测试。发现偏差时，在已有授权范围内修正并复验。

## 选择安装包

两个版本可以独立使用。按你平时从哪里发起工作来选。

| 在哪里给目标 | 正式版 | 谁负责交付 | 直接下载 |
| --- | --- | --- | --- |
| Codex 主聊天 | [Codex Team v1.6.4](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v1.6.4) | Codex 主聊天组织独立组员、交叉复核和项目验收 | [codex-team.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.4/codex-team.zip) |
| DeepSeek Harness 项目聊天 | [DSH-Codex Task v2.2.14](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v2.2.14) | DSH 选择人数并派工，跟进互审、写回和项目测试 | [dsh-codex-task.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.14/dsh-codex-task.zip) |

[安装与升级](#安装) · [版本验证](#版本验证) · [变更与 SHA-256](CHANGELOG.md) · [GitHub Actions](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml)

## 给一个目标试试

在目标项目打开新的聊天，说出业务要求即可。

> 让预约系统按门店营业时间接受预约。打烊前可以完成的预约应当成功，跨过打烊时间的预约应当被拒绝。补齐边界测试，跑完项目测试再交付。

**Codex Team** 会先检查需求、源码和测试。工作可以独立验收时，主聊天给 2–8 个独立根会话分配职责，例如「营业时间校验」和「预约接口」。每人只在自己的草稿中改动，另一名组员复核候选。写回前核对文件和依赖，主聊天在原项目验证实际行为。单项小改和纯问答可以直接完成。

也可以说 **「子主会话」** 指定第一版协作，或使用 `$codex-team`。如果当前聊天已经说清目标，只发「子主会话」即可。组长和组员可按需调用原生子智能体，工具、权限、数量及嵌套深度服从宿主实际设置。[开发与原生委派](references/development.md)

**DSH-Codex Task** 由 DSH 在项目聊天中调用原生工具 `codex_delegate` 并跟进工作回执。也可用 `/dsh-codex-task` 显式调用。[第二版使用说明](references/dsh.md)

## 本次更新

**Codex Team v1.6.4** 增加 Windows 桌面测试历史清理。程序在后台清理完成、连续 3 次刷新“最近”均未发现本轮目标后，核对项目迁移列表、历史置顶记录和描述缓存。当前置顶会话仍受保护。若同一客户端把已清掉的旧值重新写回，下次收尾会按凭据复查，不会对旧会话再次调用删除或归档。[核验范围与限制](references/test-cleanup.md#历史引用和客户端回写)

**DSH-Codex Task v2.2.14** 同步两版共用的测试收尾模块、文档和安装清单。DSH 的模型、权限和派工流程保持不变，工作会话不会触发 V1 的桌面清理。[实测结果与校验值](CHANGELOG.md#历史引用验收)

### 协作与恢复

- **明确交付要求。** V1 的团队计划和单项任务可分别填写 `deliverables`、`acceptance`。作者看到共同要求、自己的任务和必要依赖。复核人能核对完整要求与候选组合。原有只写 `goal` 的计划仍然可用。[计划示例](references/development.md)
- **中断后只补缺项。** V1 组长用 `--status` 查看原回执，确认原执行者退出后，在原工作区和运行目录用 `--resume` 接续。已核实的有效答复继续复用。候选改变后重新互审，状态不明时不重派。v1.6.0 的旧记录仍按原提示和签名校验。[恢复方法](references/development.md#启动与恢复)
- **核查原生助手。** 回执记录可观测的父子关系和回合状态。有 `pending_agents` 时，原进程退出后可用 `--refresh-agents` 查询最新状态，复查过程不派工。`checked` 表示已记录的助手没有待定项，失败和中断会单独列出。
- **一次性测试收尾。** 仅收尾本轮登记且归属明确的测试会话。Desktop 只剩无主写锁标记时，整批最多等待 18 秒。后台清理、Recents 复查和适用的历史引用核验分别出具结果。[收尾与重查](references/test-cleanup.md)
- **独立安装包。** V2 包含所需的共享模块和随包测试，可以单独解压安装。

**模型与强度。** V1 新建组员默认 `gpt-6.3-astra / ultra`，按任务或整组指定的模型和强度逐字段生效。临时低强度测试可传 `--effort low` 或在计划顶层写 `{"profile":{"effort":"low"}}`。不支持的组合会报错，续跑沿用原设置。V2 默认 `gpt-6.2-sol / ultra`，`routine` 用 `gpt-6.2-sol / medium`，`complex` 用 `gpt-6.2-astra / ultra`。

## 安装

两版都需要 Python 和已登录、支持 App Server 动态工具的 Codex CLI。推荐使用 Python 3.11 或更新版本。Windows 桌面测试的侧栏核验还需要当前用户可访问的 Codex Desktop 和系统辅助功能接口。

- **第一版**　解压 V1 安装包，在解压出的技能目录运行 `python -X utf8 scripts/install_codex.py`。安装器将运行文件放入 `$CODEX_HOME/skills/coordinate-codex-sessions`（默认 `~/.codex/skills/coordinate-codex-sessions`），并在当前生效的用户级 Codex 指引中登记自动分工规则。新开的 Codex 主聊天会读取该规则。在已有技能目录内运行安装器可恢复分工规则，要求安装清单完整且文件与基线一致。
- **第二版**　安装并配置 DeepSeek Harness 后，解压 V2 安装包，在解压出的技能目录运行 `python -X utf8 scripts/install_dsh.py`。若 DSH 正在运行，空闲时重新打开它，再进入新的项目聊天并说出业务目标。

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

### 从命令行启动 DSH 派工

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
4. **保留可复查的结果。** 第一版在私有运行目录保存 `plan.json`、派工检查点 `dispatch.json`、逐轮提案、复核意见以及含会话 ID 和文件哈希的 `result.json`。发现原生助手时另存 `native-agents.json`。只读调查另有 `report.md` 和保存任务进度的 `board.sqlite3`。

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

在支持的 Windows Desktop 中，一次性测试会话的标题带有本轮登记的 UUID 标记。后台清除后，工具只对已核实的测试条目调用原生归档控件。正常协作不触发这套流程。使用 v1.6.2 或更新版本时，请分别核对测试退出码、`cleanup.status` 与 `recents.status`。侧栏通过需满足 `checked`、`stable_checks = 3` 且 `remaining` 为空。原有项目折叠时，程序保留折叠状态，`scope = recents` 只覆盖“最近”。`pending` 或 `unverified` 均需保留回执，按原目录复查。[自动收尾与重查](references/test-cleanup.md#刷新后复查)

从 v1.6.4 起，适用的桌面测试还会报告 `metadata.status`。`removed` 统计本轮移除的历史条目，`replayed` 统计再次写回的旧值。私有摘要位于 `$CODEX_HOME/.codex-team-test-history`，不包含明文会话 ID 或聊天描述。核验随测试收尾或 `finish` 运行，没有后台监听器。

## 版本验证

发布前在 Windows 和 Ubuntu 分别运行完整测试，再按用例 ID 核对结果。两个系统都跳过某项、清单不一致、证据缺失或有失败时，[发布工作流](.github/workflows/verify.yml) 会阻止发布。GitHub Actions 中的 **Verify cross-platform test coverage** 会列出只在一个系统通过的用例。

| 检查 | Windows | Ubuntu | 合并核验 |
| --- | --- | --- | --- |
| 仓库 Python | 579 通过，5 项不适用 | 581 通过，3 项不适用 | 584 项均有通过记录 |
| 仓库 Node | 9 通过 | 9 通过 | 9 项均在两端通过 |
| 单独解压的 DSH ZIP | Python 100 通过、1 项不适用，Node 9 通过 | Python 100 通过、1 项不适用，Node 9 通过 | 101 项 Python 和 9 项 Node 均有通过记录 |

随包测试是仓库测试的子集，单独运行用于发现遗漏的依赖。Windows 跳过的 5 项涉及 Linux 文件租约与编辑冲突保护（4 项）和 POSIX 脚本退出码（1 项）。Ubuntu 跳过的 3 项涉及 Windows 桌面桥接、PowerShell 侧栏和 Windows 路径恢复。[平台用例及安装升级范围](CHANGELOG.md#历史引用验收)

### 在本地复验

在仓库根目录运行以下命令。安装与升级检查使用临时目录。`--bundled-tests` 还会验证从 ZIP 解压的 Python 和 Node 测试，省略这个开关时升级检查只需 Python。

```sh
python -B -m unittest discover -s tests -v
node --test tests/test_dsh_native.cjs tests/test_abort.cjs
python -B tools/check_upgrade.py --bundled-tests
python -B tools/publish_releases.py
```

### Codex Team v1.6.4 桌面实测

“最近”移除标题后，客户端仍可能在保存新置顶或归档时写回旧的项目列表和描述。实测先确认了这种回写，随后用已安装的新版复查。最终双组员测试自动处理了 2 条新迁移引用及 31 条写回引用，连续 3 次刷新通过。另一次重复收尾中，程序没有再次删除或归档会话。置顶保护、描述变化和恢复日志的核验范围见[历史引用验收](CHANGELOG.md#历史引用验收)。

### Codex Team v1.6.3 桌面实测

在 Windows 桌面的门票结算项目中，两名独立组员实现了套票计费和退款分摊，互审后通过 16,725 项核算。用原生控件临时置顶一条测试聊天后，程序保留了它，只清理另一条。取消测试置顶后，原回执只补删一条，再次执行没有重复删除。试验前已有的未归档会话和置顶顺序均保留。[置顶保护和重试验证](CHANGELOG.md#置顶保护验收)

### Codex Team v1.6.2 桌面实测

从 Windows Codex Desktop 主聊天运行安装版，用装箱项目验证正常入口。两条测试会话分别完成装箱和面单计算，交叉复核后，组长验证了 18,611 组输入。先确认两条标题都已显示在“最近”，随后自动逐条移除，连续 3 次刷新均未再看到这两条会话。另在真实窗口中模拟首屏漏报，验证刷新能找到本轮条目并重新核验归档。客户端再次同步后，合并检查 8 批共 13 个测试 ID，连续 3 次刷新均未发现残留。完整过程和限制见[收尾验收](CHANGELOG.md#收尾验收)。

### Codex Team v1.6.1 桌面实测

下列 Windows 记录来自 Codex Desktop 和本机 App Server。DSH-Codex Task v2.2.11 当时验证了随包程序、原生工具的离线测试和安装升级，未重新执行 DSH Desktop 账号派工。未模拟操作系统崩溃或断电。

| 场景 | Windows 本机实测 |
| --- | --- |
| 单目标开发 | 从 Windows Codex Desktop 主聊天通过本机 App Server 发起全新协调会话。只给停车计费业务目标，未指定人数或分工。协调会话自行分出计费和命令行两个独立根，交叉批准后交付代码、用例和说明。项目测试 5 项通过，外层另验 10,001 个计费输入、18 次正常调用和 5 次非法调用。三条测试会话的后台及挂载侧栏均已核对。 |
| 中断与升级 | 分别从 v1.6.0 和新版开始。两个独立组员互审时，中断尚未完成的一方，用新版在原目录恢复。两次均只补发一份复核，各通过 1,901 组输入。再次续跑没有新增回合。 |
| 收尾 | 对一个测试脚本在首回合前报错留下的两个空根，原回执复查确认宿主无回合后完成清理，保留原失败退出码。另用临时数据模拟 9 秒写锁，使用真实 Windows 持锁查询和模拟删除入口验证等待。 |
| 原生委派 | 另一次真实测试中组员派生助手、助手再派生一层。核对父子关系、两个完成事件、三方回合的 `gpt-6.3-astra / low` 和完全访问权限。一个后代仍有写锁标记。组长核验并通过宿主归档该后代，按原回执完成清理及侧栏复查。 |
| 发布前验证 | 两批各两名独立组员分工并交叉复核。四条测试会话的后台记录均已清除。首次侧栏检查未取得有效证据，复查一度为空，刷新后又显示三条旧标题。按原回执核对并调用桌面归档，再次合并检查四个 ID，已挂载侧栏无残留。 |

<details>
<summary>查看旧版本及其他历史实测记录</summary>

| 场景 | Windows 本机实测 |
| --- | --- |
| 第一版 v1.6.0 候选包 · 互审途中续跑 | 从 Windows Codex Desktop 主聊天运行安装后的脚本。在两个独立项目中分别测试宿主返回中断、协调进程退出。每次均启动两名组员，各提交一次。互审中一份完成，另一份中断。恢复后只向被中断的复核人发送一次请求，再次恢复没有新增回合。每次通过 1,001 组输入。 |
| 第一版 v1.6.0 候选包 · 原生助手 | 一名组员派出助手，助手继续派生。每次核对两层父子关系、结束回执和实际回合配置，均为 `gpt-6.3-astra / low`。另用新连接从宿主补查真实助手的已结束回合。清理后核对了后台记录和已挂载的桌面侧栏。 |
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

</details>
