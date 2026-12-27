# 安装、分工与恢复

[回到首页](../README.md) · [安装与升级](#安装) · [历史实测](verification.md)

## 协作与恢复

- **明确交付要求。** V1 的团队计划和单项任务可分别填写 `deliverables`、`acceptance`。作者看到共同要求、自己的任务和必要依赖。复核人能核对完整要求与候选组合。原有只写 `goal` 的计划仍然可用。[计划示例](development.md)
- **中断后只补缺项。** V1 组长用 `--status` 查看原回执，确认原执行者退出后，在原工作区和运行目录用 `--resume` 接续。已核实的有效答复继续复用。候选改变后重新互审，状态不明时不重派。v1.6.0 的旧记录仍按原提示和签名校验。[恢复方法](development.md#启动与恢复)
- **核查原生助手。** 回执记录可观测的父子关系和回合状态。有 `pending_agents` 时，原进程退出后可用 `--refresh-agents` 查询最新状态，复查过程不派工。`checked` 表示已记录的助手没有待定项，失败和中断会单独列出。
- **组员完成提醒。** 支持的宿主按本次组员回执标记已读，保留主聊天和重要异常提醒。[边界与恢复原提醒的方法](development.md#组员完成提醒)
- **一次性测试收尾。** 仅收尾本轮登记且归属明确的测试会话。Desktop 只剩无主写锁标记时，整批最多等待 18 秒。后台清理、Recents 复查和适用的历史引用核验分别出具结果。[收尾与重查](test-cleanup.md)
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

这个入口支持已有 DSH 账户登录和当前 headless 配置的模型。修改模式适用于能分成互不重叠文件的工作，支持普通 UTF-8 文本，单文件上限 2 MiB，文件系统需支持硬链接。原生工具绑定到 DSH 聊天的工作目录。只读会话可发起研究。完整参数、回执位置及中断处理见 [DSH 使用说明](dsh.md)。

安装器遇到并发修改或中断会报告恢复日志，路径含 `operations.jsonl`。请保留日志和它列出的原件，先核对本地改动。POSIX 上的升级和部分删除操作会把原件留在安装目录旁的私有恢复目录中（名称含 `-install-pending-recovery-`）。跨盘时原件可能保留在原位置。详见[写回与恢复](development.md#无人值守时怎样判断是否交付)。

## 分工和复核怎样进行

1. **拆分目标。** 开发模式由第一版的 Codex 主聊天或第二版的 DSH 按可独立验收的职责决定每批的 2–8 位负责人，每位作者负责互不重叠的一组文件。只读调研模式默认使用两个工作会话，从共享任务板认领可执行的路线。
2. **让证据影响后续决定。** 例如 A 在分析性能，B 在核对服务合约。如果 B 发现考核指标是单次请求上限，A 就需要重新检查基于中位数得出的结论。有依赖的路线会等前置项通过复核再开工。
3. **由另一位会话验收。** 开发批准绑定当前候选和 `read_files` 登记的关键依赖。调研在证据变化后重新核验；正式退回的路线需要新版本和独立批准。证据冲突仍未解决时，报告保留争议和阻塞原因。
4. **保留可复查的结果。** 第一版在私有运行目录保存 `plan.json`、派工检查点 `dispatch.json`、逐轮提案、复核意见以及含会话 ID 和文件哈希的 `result.json`。发现原生助手时另存 `native-agents.json`。只读调查另有 `report.md` 和保存任务进度的 `board.sqlite3`。

## 直接从 Codex 使用

第一版开发分工支持普通 UTF-8 文本文件，单文件最多 2 MiB，文件系统需支持硬链接。按执行和轮审职责给每位工作者配置 `tasks[].profile`。困难或重要的职责分别可用 `{"difficulty":"complex"}` 或 `{"difficulty":"important"}`。整批适用同一设置时可用计划顶层 `profile`。开发回执记录经核对的独立根会话模型和思考强度。[开发模式与运行回执](development.md)

只读调研可以直接说「用 `$codex-team` 分十条路线调查这个问题」。在要分析的项目目录运行下例也能生成协作报告。

```powershell
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$entry = Join-Path $codexRoot 'skills/coordinate-codex-sessions/scripts/auto.py'
python -X utf8 $entry --workspace . --peers 3 --routes 10 --goal '比较十条候选路线，列出每条的依据、适用条件和结论'
```

默认自动模式为本次任务创建独立工作会话。计划中可用 `peers[].profile` 逐人配置，`--goal` 模式对应 `--peer-profiles`。查看配置示例、进度和续跑方式，参见[自动运行说明](automatic.md)。需要让指定的已有聊天参与时，参见[已有会话通信与任务板](workflow.md)。

### 调研续跑与一次性测试收尾

规划和综合阶段会复用已验证的完成记录。历史状态仍是进行中但宿主确认进程已停止时，在原总时限和尝试次数内纠正。回合仍在运行或存活状态未知时，继续等待或在预算耗尽后退出。宿主明确报告回合失败或中断时保留同批有效答复，并报告该轮失败。

一次性宿主验收按本轮登记的会话及已核验的原生后代从叶节点开始清理。仅用 CLI 做验收时，`test_cleanup.py run --cli-only` 会为本轮创建独立的 Codex 目录。该目录从未观测到 Desktop catalog 时，回执可将这项检查记为不适用。会话归属、置顶、状态、父子关系、日志和写锁仍须核验。原先存在的 catalog 消失、无法读取、结构不受支持或缺少置顶状态证据时，清理保持待处理。用原回执执行 `finish` 可重试收尾，复用原测试退出码。

在支持的 Windows Desktop 中，一次性测试会话的标题带有本轮登记的 UUID 标记。后台清除后，工具只对已核实的测试条目调用原生归档控件。正常协作不触发这套流程。使用 v1.6.2 或更新版本时，请分别核对测试退出码、`cleanup.status` 与 `recents.status`。侧栏通过需满足 `checked`、`stable_checks = 3` 且 `remaining` 为空。原有项目折叠时，程序保留折叠状态，`scope = recents` 只覆盖“最近”。`pending` 或 `unverified` 均需保留回执，按原目录复查。[自动收尾与重查](test-cleanup.md#刷新后复查)

从 v1.6.4 起，适用的桌面测试还会报告 `metadata.status`。`removed` 统计本轮移除的历史条目，`replayed` 统计再次写回的旧值。私有摘要位于 `$CODEX_HOME/.codex-team-test-history`，不包含明文会话 ID 或聊天描述。核验随测试收尾或 `finish` 运行，没有后台监听器。
