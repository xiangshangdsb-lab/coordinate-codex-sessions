# 更新记录

## 2026-12-26 · Codex Team v1.6.10 与 DSH-Codex Task v2.2.20

### 长任务恢复与文件读取

| 安装包 | 文件数 | SHA-256 |
| --- | ---: | --- |
| [Codex Team](dist/v1.6.10/codex-team.zip) | 28 | `aae8881802845088e2ad54bba74e661d7253ce946ed3ae835f4d55a766e77adb` |
| [DSH-Codex Task](dist/v2.2.20/dsh-codex-task.zip) | 53 | `2fa47a67e385a72ff67e7e2fb63cc62b9fb2e3ea2c6f36136353bb086c118e45` |

- **恢复长任务。** 之前，调研恢复把未知状态的 20 秒保护时间也应用于宿主明确报告 `live=True` 的工作。现在继续等待这份原任务，并受整轮截止时间约束。无法确认存活状态时仍保留 20 秒保护，明确停止的任务仍沿用有限纠正。模拟任务在恢复后运行 25 秒再完成时，不再被误判为通信异常；没有重复执行工作，只有一次独立复核。
- **减少文件分页内存。** `workspace_read` 保留原有整份字节读取、文件身份、链接、大小和变更检查，按 64 KiB 块解码并只保留请求的字符片段。仍检查未展示的全部编码和二进制尾部，返回当前完整文件的摘要，没有缓存或跳过校验。事务和安装文件的读取逻辑保持不变。
- **找回真正的失败原因。** DSH 子任务已保存失败结果、桥接在最终回执写入前中断时，状态查询会在两个运行锁都释放后核实身份，恢复具体错误、工作会话和独立复核意见。活动中的桥接或手动续跑优先，外来或损坏结果不会修复回执。状态修复不重新派工、不修改项目文件，未变化的回执不重复写入。

#### 文件读取内存对照

基线为已合入的 `fca2dbd7`。使用同一份 [measure_workspace_read.py](tools/measure_workspace_read.py)，对每份 8 MiB 文件读取前 80 个字符。输入文件在开始跟踪前生成，统计单次公开读取接口调用期间的 Python 分配峰值。

| 文件内容 | v1.6.9 峰值字节 | 本版峰值字节 | 约减少 |
| --- | ---: | ---: | ---: |
| ASCII | 16,781,722 | 8,588,934 | 48.8% |
| ASCII，末尾一个 emoji | 50,334,079 | 8,850,114 | 82.4% |
| UTF-16 小端 | 12,586,393 | 8,752,948 | 30.5% |

运行 `python -B tools/measure_workspace_read.py --root <待测源码目录>` 可复验；各次分配字节数可能略有浮动。这不是进程总内存、磁盘读取量、token 或整轮耗时测量。两版返回的文本、下一页偏移及完整文件摘要一致。另一位审阅者另做了 1,044 组接口结果与异常逐字节对照，覆盖 UTF-8/BOM、UTF-16 双字节序、多块边界、空文件、越界偏移及无效尾部，结果均一致。

#### 恢复与状态验证

新增调研回归证明：已确认存活的原任务超过 20 秒后正常完成；持续运行的任务仍在 30 秒整轮预算结束；失去存活确认后重新遵守未知状态保护；确认停止后只使用有限纠正。文件回归包含大文件分配上限、跨编码边界分页和同大小、同修改时间的尾部变化。

DSH 回归模拟了子任务已失败而父回执原子写入中断，核对真实错误和复核拒绝证据。另覆盖活动运行锁、待处理确认请求，以及 13 种外来或损坏字段。三项实现均由另一位审阅者复验。本轮未调用真实模型或桌面客户端；跨平台结果以对应提交的 [GitHub Actions](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) 为准。

本地 Linux 完整 Python 清单 680 项：677 项通过、3 项 Windows 专属跳过；Node 10 项通过。单独解压的 DSH ZIP 中 Python 175 项通过、1 项 Windows 专属跳过，Node 10 项通过。两版首次安装、重复安装、从 v1.6.9／v2.2.19 升级、本地修改保护及确定性重建均通过。

## 2026-12-26 · Codex Team v1.6.9 与 DSH-Codex Task v2.2.19

### 运行开销与复核输入

| 安装包 | 文件数 | SHA-256 |
| --- | ---: | --- |
| [Codex Team](dist/v1.6.9/codex-team.zip) | 28 | `c97019f37ccacccc4a876c627ac6f4deffd35debbf9eff988f6fe8eac7df29cc` |
| [DSH-Codex Task](dist/v2.2.19/dsh-codex-task.zip) | 50 | `35577e84242b5724f6398ff760984a5f70334757afa693636b949c9de6fa5ff2` |

本版包含上一轮 v1.6.8／v2.2.18 的仓库构建改动，并继续优化本地读取与 DSH 复核说明。

- **状态与报告。** 任务、依赖和资源在同一事务中批量读取，默认状态仍返回完整事件历史，租约 token 仍隐藏。报告省去未使用的事件表，保留当前结果、独立复核、历史退回理由及依赖证据。
- **确认请求。** 各请求按独立票据安排下一次检查，其他组员的进度消息不再触发重复文件读取。新请求立即检查，重复 ID 仍核对内容及新答复。交叉复核发现的较短后续操作截止时间问题已补回归：原检查时间超出新截止时间时立即检查，避免漏掉已提交的决定。
- **DSH 复核输入。** 编辑任务只重复附上自身文件和声明只读依赖的摘要，检查职责仍保留全部摘要。完整候选、整批组合、批准凭据和写回事务继续绑定全部冻结输入，其他任务的依赖发生变化仍会阻止整批写入。
- **DSH 输出。** 无界面验收最多排队 64 个输出事件，由消费速度控制继续读取，避免提前缓冲整份日志。事件保持完整和顺序；异常、超时及关闭消费者后，读取线程可结束。单条事件没有新增字节上限。

#### 离线对照

基线为 `f32fae73`。下表使用同一份 [measure_dsh_reviews.py](tools/measure_dsh_reviews.py)，在八位模拟组员各完成一次派工和一次独立互审的样例中，统计提示及输出结构的**字符数**。每人声明对应数量的文件，仅在其中一个文件提交 100 字符替换。

| 每人声明文件 | 上一构建字符 | 本版字符 | 减少 |
| ---: | ---: | ---: | ---: |
| 1 | 44,648 | 40,040 | 10.3% |
| 8 | 105,016 | 66,696 | 36.5% |
| 32 | 316,392 | 161,256 | 49.0% |

运行 `python -B tools/measure_dsh_reviews.py --root <待测源码目录>` 可复验。这里不是 token 计数；没有包含宿主上下文、模型回复、工具交互及缓存，不能换算成实际账单降幅。

128 条路线的状态快照从 388 次 SQLite 读取降至 6 次。按 [measure_research.py](tools/measure_research.py) 的完整运行口径，独立路线读取从 12,584 次降至 12,201 次，逐条依赖的路线从 15,879 次降至 15,496 次；两者均保留 128 次工作和 128 次独立复核。完整运行减少约 3.0% 和 2.4% 的读取，没有测得稳定的整体耗时改善。另一个确定性回归中，128 条连续进度通知触发的缺失答复文件读取从 129 次降至 1 次。这些数字只反映本地读取开销。

#### 验收范围

新增回归覆盖批量状态的字段和顺序、报告证据、密集进度下的新请求和答复、较短截止时间、全批次依赖漂移以及输出积压后的关闭和超时。互审分别发现并修复了截止时间问题，再由另一位审阅者复验。

本地 Linux 完整 Python 清单为 667 项，664 项通过、3 项 Windows 专属跳过；Node 10 项通过。单独解压的 DSH ZIP 中 Python 151 项通过、1 项 Windows 专属跳过，Node 10 项通过。已核验首次安装、重复安装、本地修改保护，以及从正式版 v1.6.7／v2.2.17 和仓库构建 v1.6.8／v2.2.18 升级。确定性重建与安装包内容逐字节一致。

用模拟 RPC 从 v2.2.17 和 v2.2.18 各建立首次写入前、写入一份文件后和已提交三类事务，再用新版连续恢复两次；六个场景均不重新派工，并继续拒绝后来发生的依赖漂移。保留旧版 V1 提示签名回归。两版安装包需通过 [完整测试、升级及跨平台覆盖检查](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) 后才由工作流发布。本轮未使用真实模型、登录桌面客户端或改动用户实际会话。

## 2026-12-26 · Codex Team v1.6.8 与 DSH-Codex Task v2.2.18

### 多人互审与调研调度

| 仓库构建 | 文件数 | SHA-256 |
| --- | ---: | --- |
| [Codex Team](dist/v1.6.8/codex-team.zip) | 28 | `9a83acc5571c17720c138033f7a680e53eac14a265a7ce5e65a64cb4d0873736` |
| [DSH-Codex Task](dist/v2.2.18/dsh-codex-task.zip) | 49 | `f7747eabbf2003d029baf7127becd3240d40631abb16b824e421e25f9af08fd5` |

- 互审时，主审提案保留全文。没有共同声明路径的较长改动先给出摘要和路径，复核者通过 `review_read` 分页读取相关内容。共享依赖、只读核查和旧版续跑沿用原有篇幅规则。批准仍绑定整批候选。
- 调研在同一事务中批量读取任务状态和本轮审批，写回前重新核验。生成报告时逐条读取结果，保留历史复核意见，跳过归档的派工提示。跟进调研可用 `--status DIR --wait 30`，遇到待办提前返回。
- DSH 复用当前批次已冻结文件的摘要，复核追加的依赖会单独登记。升级时识别字段顺序不同的同名插件，防止重复注册。两版确认请求均严格核对选项和值类型。

#### 离线测量

使用本轮 [measure_prompts.py](tools/measure_prompts.py) 在上一正式版 `a962102` 和本轮代码根目录运行。下表是每位组员各自替换一份 60 行规则表、互审一次的合成任务，路径独立且无共用依赖。统计按 `o200k_base` 计算的派工与互审提示及输出结构。未计入后续按需读取、宿主上下文、模型回复或缓存，不能直接换算为账单降幅。

| 样例 | 上一正式版输入 token | 本轮输入 token | 降幅 |
| --- | ---: | ---: | ---: |
| Codex Team 2 人 | 3,814 | 3,814 | 0% |
| Codex Team 4 人 | 12,909 | 6,331 | 51.0% |
| Codex Team 8 人 | 47,048 | 15,949 | 66.1% |
| DSH 2 人 | 3,892 | 3,892 | 0% |
| DSH 4 人 | 13,486 | 6,908 | 48.8% |
| DSH 8 人 | 49,654 | 18,555 | 62.6% |

两版的 100 字符短编辑样例输入量不变。若其他任务也涉及当前接口，应读取相关改动全文，额外工具调用可能抵消节省。

[measure_research.py](tools/measure_research.py) 在两个模拟工作会话、128 条路线、每条 1,000 字符结论的场景统计任务板 SQLite 读取语句。相互独立的路线从 78,631 次降至 12,584 次，逐条依赖的路线（`--chain`）从 355,744 次降至 15,879 次。各场景均保留 128 次工作和 128 次独立复核。查询次数只反映本地开销。

#### 安装与恢复

从 v1.6.7 和 v2.2.17 验证安装、重复安装、升级与本地修改保护。另用模拟通信从 5 个旧版本和本轮构建恢复中断的双人互审。四人样例分别使用 v1.6.7 和 v1.6.8 开始，再用 v1.6.8 连续恢复两次，均只补发一次缺失的复核请求。未使用真实模型或桌面客户端。

## 2026-12-26 · Codex Team v1.6.7 与 DSH-Codex Task v2.2.17

### 正式版验收与用量

| 安装包 | 文件数 | SHA-256 |
| --- | ---: | --- |
| [Codex Team](dist/v1.6.7/codex-team.zip) | 28 | `a968121812f64df737cf1d243408f188e5ff1957aee44da725e4f16c01694e76` |
| [DSH-Codex Task](dist/v2.2.17/dsh-codex-task.zip) | 48 | `26ccb773edfaa9151c8619b0b4a98f821c684c897afc5556a6d2e189e48c1224` |

本次正式发布合并了此前两轮仓库构建。默认模型和思考强度保持不变。

- **减少重复输入。** 初次派工省略空反馈，互审指引按提案类型和职责提供。Codex Team 的第 4 版提示支持原任务续跑。复核漏答或格式有误时，提示对应复核人补齐布尔值和理由，候选内容保持不变。
- **减少重复计算。** 同一批冻结文件的摘要用于派工、互审和写回清单。DSH 在复核和写回核验两个阶段各算一次共同基线摘要。每份批准仍单独核对，写入前后继续验证工作区文件。
- **避免反复等待。** Codex 在写回失败、最终回执缺失时也会显示原错误和回滚阶段。DSH 恢复调研时跟随正在运行的任务处理确认。详见[开发进度和恢复](references/development.md#启动与恢复)及 [DSH 回执](references/dsh.md#工作范围与回执)。

#### 输入量对照

同一份 [measure_prompts.py](tools/measure_prompts.py) 在三个版本的源码根目录运行。下表按 `o200k_base` 统计派工提示和输出结构的输入 token，短编辑样例每人替换 100 个字符、互审一次。调研样例由两人分担 16 条独立路线。未计入平台上下文、工具开销、模型回复或缓存。实际账单降幅取决于任务和服务。

| 样例 | 上一正式版 v1.6.4 / v2.2.14 | 上轮构建 v1.6.6 / v2.2.16 | 本次正式版 | 较上一正式版减少 |
| --- | ---: | ---: | ---: | ---: |
| Codex Team 2 人 | 2,264 | 1,578 | 1,470 | 35.1% |
| Codex Team 4 人 | 5,960 | 3,732 | 3,516 | 41.0% |
| Codex Team 8 人 | 17,768 | 9,888 | 9,456 | 46.8% |
| DSH 2 人 | 2,164 | 1,660 | 1,558 | 28.0% |
| DSH 4 人 | 5,472 | 4,272 | 4,068 | 25.7% |
| DSH 8 人 | 15,647 | 12,479 | 12,071 | 22.9% |
| 16 路调研 | 26,752 | 16,416 | 16,416 | 38.6% |

#### 升级与恢复

已在临时目录验证首次安装、重复安装、本地改动保护，以及从上一正式版和中间两轮仓库构建升级。用模拟通信分别在 v1.6.0、v1.6.4、v1.6.5、v1.6.6 和 v1.6.7 中断双人互审，再用 v1.6.7 连续恢复两次，每个样例仅补发一次缺失的复核请求。未调用真实模型或桌面客户端。[跨平台自动测试与发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml)

## 2026-12-26 · Codex Team v1.6.6 与 DSH-Codex Task v2.2.16

### 进度与续跑

| 仓库构建 | 文件数 | SHA-256 |
| --- | ---: | --- |
| [Codex Team](dist/v1.6.6/codex-team.zip) | 28 | `9eb11f3c2d79a6c9ea876c30eded5336e6d39f0bcc11b16fbb0f685cd46c3b78` |
| [DSH-Codex Task](dist/v2.2.16/dsh-codex-task.zip) | 48 | `a63849bf55b544653fafe96d416ffdf664942b40b19c8c3c47aa575807f0a21a` |

- Codex 的 [进度查询](references/development.md#启动与恢复) 区分准备改动和互审。可加 `--wait 30` 等待确认请求或最终结果，减少反复查询。已核验并保存的相同答复无需在批次结束时再次写盘。
- DSH 调研显示阶段和路线状态统计。手动续跑时检查请求归属，原任务结束后不再转交过期答复。可选进度损坏时，仍返回当前待处理的请求。
- 两版都合并同一连接内重复收到的相同待办，内容冲突时停止处理。其他组员密集发送进度时，限制未落盘日志的重复读取，保留权限核验和短时限处理。
- 主聊天简述结果和未解决项。调研复核省去无关路线清单，仍提供前置依赖、直接后续路线、原始提交及跨路线证据。默认模型和思考强度保持不变。

#### 离线对照

基线为 `c549fd7`。两位组员各自认领独立路线，每条执行和互审各一次。用同一份 [measure_prompts.py](tools/measure_prompts.py) 在两个版本根目录运行，加 `--tokens` 按 `o200k_base` 统计提示及输出结构。未计入平台上下文、模型回复、实际工具开销和缓存，不代表账单降幅。

| 调研路线 | 之前的输入 token | 当前输入 token | 减少 |
| ---: | ---: | ---: | ---: |
| 2 | 1,988 | 1,968 | 1.0% |
| 16 | 17,248 | 16,416 | 4.8% |
| 64 | 87,424 | 74,880 | 14.3% |

同一短编辑样例中，两版 2、4、8 人开发派工与互审的输入量保持不变。单独统计主聊天指引，Codex 的 `SKILL.md` 从 1,338 减至 1,247 token。DSH 项目指令在固定安装根目录 `/project` 渲染后从 529 减至 331 token。各项分开测量，不能相加推算总节省。

用模拟通信在 v1.6.0、v1.6.4、v1.6.5 的安装包中分别中断一次双人互审，再用 v1.6.6 接续。每个样例连续恢复两次，均只补发一次缺失的互审请求。此次未使用真实模型或桌面客户端。跨平台结果见 [GitHub Actions](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml)。

## 2026-12-26 · Codex Team v1.6.5 与 DSH-Codex Task v2.2.15

### 派工与复核效率

| 仓库构建 | 文件数 | SHA-256 |
| --- | ---: | --- |
| [Codex Team](dist/v1.6.5/codex-team.zip) | 28 | `d50687c436689fbc6c34b26befd707a34752a744a2748c241c91b3fad4430e61` |
| [DSH-Codex Task](dist/v2.2.15/dsh-codex-task.zip) | 46 | `191aa10c6b48114cea39a9ed4514bf50eff352361a28da6d0d1ae74a439cb1e5` |

#### 变更

- V1 的新派工采用第 3 版提示。团队要求、主审提案、邻项访问和整批摘要保留，逐文件哈希按主审任务及其依赖列出。新运行会停止对原样退回组合的重复表决，改动提案或补充证据后仍会全组复核。恢复无版本标记和第 2 版记录时按旧模板核对原签名。
- 开发进度可用 `--status --compact` 只读查询。待处理请求、错误与未决助手仍可见。原始回执和默认输出保留。状态文件结构不完整时返回 JSON 错误。
- DSH 只发一次当前职责，保留其他任务要求、全量基线和候选。漏答或格式错误时向对应会话说明原因。原生入口、桥接和开发计划检查模型参数位置，空的开发命令行覆盖值会在启动前报错。
- 调研的响应结构通过 `outputSchema` 发送一次。首轮汇总仅在确认全新运行时省去历史扫描，断线重连与续接照常查证。汇总前核对结构化证据和任务板原文，一致时避免再次转义。
- 辅助文件和目录工具支持 `limit`，默认页长、文件哈希和分页偏移量语义保留。V1 助手复查在单次刷新内复用已确认的父级关系，下次重新查证。一个父节点和三个子节点均待查的样例中，关系读取从 7 次降至 4 次，4 次历史核验保留。

#### 离线输入对照

基线为 `3054a22`。开发样例每人负责一个文件，提交一次 100 字符替换，每人独立复核一次。调研样例由两人完成 16 条独立路线，统计 16 次工作和 16 次复核。按 `o200k_base` 分别计算提示与紧凑序列化的输出结构后求和。临时路径前缀和调研标识已归一化。

| 场景 | 基线 token | 新版 token | 减少 |
| --- | ---: | ---: | ---: |
| Codex Team · 2 人 | 2,264 | 1,578 | 30.3% |
| Codex Team · 4 人 | 5,960 | 3,732 | 37.4% |
| Codex Team · 8 人 | 17,768 | 9,888 | 44.3% |
| DSH · 2 人 | 2,164 | 1,660 | 23.3% |
| DSH · 4 人 | 5,472 | 4,272 | 21.9% |
| DSH · 8 人 | 15,647 | 12,479 | 20.2% |
| 调研 · 16 条路线 | 26,752 | 17,248 | 35.5% |

在任一待比较版本的仓库根目录运行新版 [measure_prompts.py](tools/measure_prompts.py)。默认按字符统计，已安装 `tiktoken` 的环境可加 `--tokens`。本次在 Linux 使用相同词表与分词规则做离线计数。统计范围不含宿主的系统消息、历史、工具交互、推理和生成内容，不代表实际账单。大提案仍保留主审全文。在 [20,000 字符替换样例](tools/measure_reviews.py)中，V1 八人单轮复核提示合计从 198,920 降至 185,944 字符，降幅约 6.5%。

#### 本地核验

Linux 下 Python 3.12 通过 599 项，另有 3 项限 Windows。Node 24 通过 10 项。单独解压的 DSH 包通过 110 项 Python 测试，另有 1 项限 Windows，Node 通过 10 项。两版均核验首次安装、从上一版升级、重装、保留用户修改及安装清单。没有调用在线模型、登录桌面客户端或改动真实会话。跨平台结果见对应提交的 GitHub Actions。

## 2026-12-17 · Codex Team v1.6.4 与 DSH-Codex Task v2.2.14

### 历史引用验收

| 正式版 | Release 附件 | 仓库副本 | SHA-256 |
| --- | --- | --- | --- |
| [Codex Team v1.6.4](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v1.6.4) | [codex-team.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.4/codex-team.zip) | [28 个文件](dist/v1.6.4/codex-team.zip) | `83f50160898607f407d9c4b46ac613361648e797aa119665ae6630e1e2272aa0` |
| [DSH-Codex Task v2.2.14](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v2.2.14) | [dsh-codex-task.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.14/dsh-codex-task.zip) | [44 个文件](dist/v2.2.14/dsh-codex-task.zip) | `92c469bbddd419ef63f0d127fe38e0a1840c7dc930c050bd82ae42b00d5c8fb2` |

#### 修复内容

- 原生删除和“最近”刷新都通过后，Windows Desktop 仍可能保留项目迁移、历史置顶和描述缓存中的测试引用。V1 现在会在原回执、删除凭据、账号、数据库和整棵树均通过核验后处理这些引用。仅更新当前账号的对应字段，本机列表还需匹配原目录。
- 客户端保存新值时可能把内存中的旧列表一起写回。再次收尾时，程序会核对之前已清除条目的摘要。摘要绑定客户端进程和启动时间、账号、目录、数据库文件、字段、会话 ID 及适用的描述原值。回写复查没有会话删除、归档和派工权限。
- 实际置顶、活动源、恢复的日志、附属记录、写锁、其他账号或远端同号冲突都会阻止处理。更新前后分别复查，事务内核对旧值和变更行数，提交后重新连接。原业务退出码优先。新的 `metadata` 回执分别统计本轮移除和已验证的旧值回写。
- 本机私有目录 `$CODEX_HOME/.codex-team-test-history` 保存不可直接还原为原文的摘要及一个空的互斥文件。程序不保存明文测试 ID、描述或账号到该目录。权限异常、凭据损坏或来源不明时停止操作。程序只在收尾时运行，最后一次检查后客户端仍可能更新缓存。[运行条件与回执](references/test-cleanup.md#历史引用和客户端回写)
- Windows 的进程令牌可能指定管理员组为新文件的默认所有者。初次 GitHub Windows 检查发现旧判断过严。现在只在令牌默认所有者也匹配时接受这一所有者，仍要求受保护的目录权限，拒绝额外的可写账号。
- V2 同步共用的两个模块、安装清单和文档。DSH 派工不进入 V1 桌面测试清理流程。两版的模型策略、思考强度、工具权限、独立互审及原生委派策略保持不变。

#### Windows 实机验证

| 场景 | 观察结果 |
| --- | --- |
| 历史残留 | 从已有测试证据核实 16 个 ID，共 16 条迁移引用、1 条历史置顶和 1 条描述。移除后从独立连接核验结果，并比对无关条目的内容、顺序及当前置顶状态。 |
| 客户端回写 | 对新建的测试聊天临时置顶，再解除测试置顶并完成归档。实际观察到客户端写回已清除的旧值。仅处理当前批次的初版方案无法覆盖这一情况，随后补充了跨批次的字段摘要与复查。 |
| 置顶保护与续接 | 由两个独立会话实现套票计费和退款分摊并交叉复核，16,725 项核算通过。置顶时保留该会话，使用原回执继续时只补删剩余的一条。该次收尾核实本轮 4 处历史引用及旧批次写回的 22 处引用。当前置顶顺序保持不变。 |
| 正常自动收尾 | 在正常的双组员验收中，先确认两条测试标题均出现在“最近”。安装版自动处理两条新迁移引用和 25 条旧迁移引用，连续 3 次刷新均未见目标，程序退出码为 0。 |
| 日志保护复验 | 独立复验了异日恢复的日志、旧式 UUID、归档子目录和链接边界。安装版在下一组测试中移除 2 条本轮迁移引用和 27 条写回引用。重复 `finish` 时，删除、归档及两类元数据变更均为 0，原封存、业务回执和摘要文件的哈希保持不变。 |
| Windows 所有者兼容修复后 | 一次测试的额外界面观察脚本在同步期间退出 1，保留失败码，程序完成了该批次的后台、侧栏和历史清理。改用只读观察的新批次已先看到两个目标。16,725 项业务核算通过，安装版一次收尾自动清除本轮 2 条、写回 31 条迁移引用，连续 3 次刷新通过，退出码为 0。 |

初次清理后再执行置顶和归档，可能反复触发相同回写。上表各次观察的计数有重叠，不能相加当作会话数。本次与此前的实测累计复查 42 个测试 ID，在活动和归档日志、会话历史、队列、桌面目录、当前置顶和上述历史字段中均无匹配。客户端同步后又独立刷新 3 次，均未在“最近”及已加载的侧栏中发现目标。窗口切回用于触发同步并观察列表，正式收尾程序不抢焦点或重启客户端。

新增 54 项离线用例，覆盖事务回滚、换账号和换库、跨批次回写、非目标内容保护、锁与恢复路径。Windows Python 3.8 和 3.11 各通过 579 项，另 5 项仅适用 Linux 或 POSIX。Ubuntu 通过 581 项，另 3 项仅适用 Windows。合并核对 584 个用例 ID，均有通过记录。两端各通过 9 项 Node 测试。独立 DSH ZIP 的 Python 子集合并覆盖 101 项，两端各通过 9 项 Node 测试。两版均检查首次安装、从 v1.6.3 或 v2.2.13 升级、重装和用户修改保护。

实机验收用 `gpt-6.3-astra / low`。旧记录的专项处理仅覆盖有历史证据和明确授权的测试 ID。公开安装包没有按任意 UUID 清缓存的命令。未重测 DSH Desktop 登录派工及最终答复，未模拟断电。

## 2026-12-17 · Codex Team v1.6.3 与 DSH-Codex Task v2.2.13

### 置顶保护验收

| 正式版 | Release 附件 | 仓库副本 | SHA-256 |
| --- | --- | --- | --- |
| [Codex Team v1.6.3](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v1.6.3) | [codex-team.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.3/codex-team.zip) | [26 个文件](dist/v1.6.3/codex-team.zip) | `127b98ff9c55c453d9bc5e2396640328f9b34172a3d59835dc76749a01c48a06` |
| [DSH-Codex Task v2.2.13](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v2.2.13) | [dsh-codex-task.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.13/dsh-codex-task.zip) | [42 个文件](dist/v2.2.13/dsh-codex-task.zip) | `c4b69a24573c1b012830133726ee6a195521f82a52ddcb5eb7e2c38a18ca79ff` |

#### 什么时候会暂停清理

- V1 仅清理已登记的一次性测试会话及已核实的后代。桌面端可能已经把置顶信息写入 SQLite，旧 JSON 和会话状态表仍显示未置顶。现在程序会同时读取这些来源。任何一处命中目标都会保护它，其他账号的空列表和单独的排序记录不能证明目标未置顶。
- 启动器记下已发现的置顶库身份。收尾时在原回执中保存首次观测结果，删除前、目录修复时和刷新前后都复查。库被替换、消失、结构不受支持或持续变化且无法读到稳定结果时，保留回执。原库恢复或用户主动取消置顶后，可以用原目录执行 `finish`，不重跑业务测试。
- 原生归档和 CLI 删除由宿主执行。清理不会替用户取消置顶或写入客户端偏好。历史项目迁移标记、曾经置顶的标记及描述缓存可能继续保存 ID。判断“最近”有无残留，需检查实际会话、桌面目录和刷新后的可见条目。[收尾与重查](references/test-cleanup.md#刷新后复查)
- V2 同步共享文件，并修正 Windows 下超时测试的临时目录清理顺序。测试在计时结束后等自己启动的进程退出，再释放工作目录。DSH 运行时的总期限、派工、权限和模型策略保持不变。

#### 实际验证

| 场景 | 结果 |
| --- | --- |
| Windows 桌面置顶 | 旧检查在 8 个实际置顶 ID 中漏掉 5 个。新版只读核对时识别了全部 8 个。 |
| 单独保护和重试 | 通过已安装的 V1 启动门票结算项目。两名独立组员实现套票与退款，互审后通过 16,725 项核算。验收脚本使用原生控件临时置顶其中一个新测试会话。首次收尾只删除未置顶的另一个，重复 `finish` 没有重复删除。验收脚本撤销自己的临时置顶后，下一次只补删一条，再次重试删除次数为零。业务回执和封存文件保持不变。 |
| 侧栏复查 | 两次收尾各连续刷新 3 次通过。随后合并检查本轮 8 个及上轮 13 个 ID，另行刷新 3 次均无匹配。桌面再次同步后，重复 3 次刷新也没有匹配。原未归档会话和置顶顺序均保留。 |
| 失败注入 | 在 Windows 故意把测试进程的结束动作延迟 200 毫秒，原夹具 4 次均因目录占用失败，改后 4 次均通过。原超时断言不变。 |

新增 27 项置顶与交接回归。仓库共 530 项 Python 测试，Windows 上的 Python 3.8 和 3.11 各通过 525 项，另 5 项仅适用 Linux 或 POSIX。Ubuntu 通过 527 项，另 3 项仅适用 Windows。按用例 ID 合并后，530 项均有通过记录。两端各通过 9 项 Node 测试。安装检查覆盖首次安装、从 v1.6.2 和 v2.2.12 升级、重复安装和保留本地修改。单独解压的 DSH ZIP 在两端合并验证 101 项 Python 测试，另在两端各通过 9 项 Node 测试。

桌面验收使用 `gpt-6.3-astra / low`。未重测 DSH Desktop 登录后的真实派工与最终答复。未模拟断电，也未验证未来任意时刻的客户端缓存。

## 2026-12-17 · Codex Team v1.6.2 与 DSH-Codex Task v2.2.12

### 收尾验收

| 正式版 | Release 附件 | 仓库副本 | SHA-256 |
| --- | --- | --- | --- |
| [Codex Team v1.6.2](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v1.6.2) | [codex-team.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.2/codex-team.zip) | [26 个文件](dist/v1.6.2/codex-team.zip) | `b2ccaafc402514df9fe2c51856a14af9bd937e689db9b488cd31adbe0ecae4af` |
| [DSH-Codex Task v2.2.12](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v2.2.12) | [dsh-codex-task.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.12/dsh-codex-task.zip) | [42 个文件](dist/v2.2.12/dsh-codex-task.zip) | `c3534b4d3d46a02c0e05f4bdaeafe1a8827d2013b4d878fb2312d78160e24322` |

#### 修复内容

- V1 一次性桌面测试收尾会逐条核对原回执并调用原生归档。首次空列表不计入通过次数。工具在同一窗口收起并重新展开“最近”，确认列表确实卸载又恢复，最多尝试 6 次。只有连续 3 次有效刷新无残留才返回 `checked`。已折叠的其他项目保持原状，回执注明核验范围。
- 每次刷新前后复查源会话、关联、日志、锁、置顶、数据库文件身份和全宿主标记。桌面目录回写时，只有已确认删除的本地目标可在原凭据约束下做精确修复。事务内再次排除同号或标题标记冲突。无关写入使读快照过期时重新读取。观察到源 UUID 重现时持久撤销旧凭据。
- `finish` 保留原测试结果，已删除目标只做复查。用 `refresh_attempts`、`refreshes`、`stable_checks` 区分尝试、有效刷新和连续通过。重新显示的标题、已移除条目和仍需处理的目标分别记在 `reappeared`、`removed` 和 `remaining`。[收尾操作和边界](references/test-cleanup.md#刷新后复查)
- 保留模型策略、独立互审和递归委派。V2 仅同步共享收尾文件、说明和版本号。DSH 工作者不登记 V1 测试根，不调用 Windows 侧栏助手。

#### 验证记录

| 场景 | 观察结果 |
| --- | --- |
| Windows 桌面正常入口 | 从 Codex Desktop 主聊天启动已安装的 V1，装箱项目由两个独立根完成并交叉复核，18,611 组核算通过。先实测两个 UUID 标题都显示在“最近”。一次自动收尾逐条移除两条，3 次刷新均无残留，启动器退出码为 0。 |
| 首屏漏报 | 只对首次检查注入空结果。真实桌面刷新重新找到标记条目，原生归档后又连续 3 次刷新均未发现该条目。注入用于复现时间差，不能据此推断真实客户端的延迟分布。 |
| 跨批次复查 | 在客户端目录再次同步后，合并本轮 8 批共 13 个 ID，另行刷新 3 次。每次都用独立的界面读取核对“最近”和已挂载的侧栏，均未匹配到目标。后台没有这些 ID 的状态行、关联边、目录项、日志、索引或写锁。原有未归档会话仍在。 |
| 开发中的失败与恢复 | 测试脚本曾误判 Windows 路径写法，改为比较实际目录身份。另一次会议项目的 756 组业务核算通过，但 155 秒内未观察到两条标题，按失败保留退出码，未计入成功样本。两次均完成后台清理。另一次归档后仍有一条，改成逐条处理后用同一回执清除，未重跑任务或再次删除源会话。 |
| 离线回归 | 仓库 Python 在 Windows 通过 498 项，另 5 项为 Linux/POSIX 专用。Ubuntu 通过 500 项，另 3 项为 Windows 专用。两端合并按 ID 核验 503 项。Windows 内存控件夹具覆盖 117 个场景。两端各通过 9 项 Node 测试。 |
| 安装和分发 | 核验两版首次安装、从 v1.6.1 和 v2.2.11 升级、重装和并发修改保护。独立 DSH ZIP 的 101 项 Python 测试合并核验，两端各通过 9 项 Node 测试。 |

实机测试用 `gpt-6.3-astra / low`。核验只覆盖已登记 ID、已确认归属的后代和实际观察到的界面，不承诺未来任意时间的缓存状态。未重新实测 DSH Desktop 登录派工、系统崩溃或断电恢复。

## 2026-12-17 · Codex Team v1.6.1 与 DSH-Codex Task v2.2.11

| 正式版 | Release 附件 | 仓库副本 | SHA-256 |
| --- | --- | --- | --- |
| [Codex Team v1.6.1](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v1.6.1) | [codex-team.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.1/codex-team.zip) | [26 个文件](dist/v1.6.1/codex-team.zip) | `2d075a0f36c7160d5b9b6f8fe5aad1edfe6033f7012e1eb597c281834124a148` |
| [DSH-Codex Task v2.2.11](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/tag/v2.2.11) | [dsh-codex-task.zip](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.11/dsh-codex-task.zip) | [42 个文件](dist/v2.2.11/dsh-codex-task.zip) | `7549bae373c4507ca4a72706c65978ebec6fe64c9af809f156e814dd0583e668` |

### Codex Team

- 从 v1.5.8 升级后，可在互审途中接续工作。启动器逐条保存通过权限核验的答复，先按原会话、派工标记和回合 ID 查询历史。确认中断或已停止后才可补发一次，仍在运行、历史不明或身份不符时不重派。候选变化后重新互审。
- 组长可查询原生助手的父子关系、已观测回合与终态。原执行者退出后，用 `--refresh-agents` 复查待定分支。`checked` 只表示没有已记录的待定项，仍需分别核对失败和中断。宿主未暴露的分支无法据此确认。[启动与恢复](references/development.md#启动与恢复)
- 团队和单项任务都可选填交付物与验收条件。作者收到与任务有关的要求，复核人保留完整候选组合的访问方式。完整计划参与派工、复核和恢复校验。v1.6.0 未标记版本的旧断点沿用原始输入模板与签名，未知版本拒绝重派。模型和强度继续逐字段指定，错误层级或空值会在派工前报错。
- 仅当 Desktop 一次性测试预检只剩无主写锁标记时，整批最多等待 18 秒。其他入口保持 6 秒。未启动回合的根须有本轮登记、完整身份、无活动证据和两项宿主查询。侧栏助手返回非零退出码时可核对全部身份后再查一次。实际占用、置顶或证据不明时保持待处理。[收尾条件和限制](references/test-cleanup.md)

### DSH-Codex Task

- 同步共享组员提示和传输模块，保持 DSH 的模型、权限、派工及恢复流程。V1 的开发断点和测试会话登记仍由 V1 管理。
- 修复 v2.2.11 候选 ZIP 缺少 `native_agents.py` 的问题。隔离解压后，共享 RPC 交互测试中 7 个子场景曾因延迟导入失败而报错。补齐运行清单，验证实际 DSH 构造参数仍关闭 V1 后代记录。使用过候选包的用户请从上表下载正式附件，在已安装目录之外解压并重新安装。

### 发布验收

[GitHub Actions](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) 分别核对仓库和独立 DSH ZIP 的测试 ID。任一平台失败、清单不一致、两边都跳过同一项或证据缺失时，发布停止。Windows 和 Linux 都执行安装升级检查。Python 3.8 的升级校验已兼容单个末尾 CRLF，隔离环境保留 PowerShell 查找命令所需的 `PATHEXT`。

| 本地复验范围 | Windows | Ubuntu（WSL 2） | 按用例 ID 合并 |
| --- | --- | --- | --- |
| 仓库 Python | 3.8 和 3.11 各通过 462 项，跳过 5 项 | 3.14 通过 464 项，跳过 3 项 | 467/467，459 项两端均通过 |
| DSH ZIP 内的 Python 测试 | 100 项通过，跳过 1 项 | 100 项通过，跳过 1 项 | 101/101，计入上行的用例范围 |
| 仓库及 DSH ZIP 内的 Node 测试 | Node 24 两次均通过 9 项 | Node 22 两次均通过 9 项 | 每次 9/9 |

| 只适用于 | 数量 | 通过的行为检查 |
| --- | --- | --- |
| Linux | 1 | [安装与写回](tests/test_codex_install.py) 在不支持文件租约时保留原件和已批准的改动。 |
| Linux | 3 | [并发编辑和恢复](tests/test_late_receipts.py) 在模拟不支持读取租约时，保护外部删除、替换和后续写入，并核对清理中断后的重复恢复。 |
| POSIX | 1 | [DSH 退出码](tests/test_dsh_receipts.py) 区分无扩展名的 shell 包装脚本和直接测试进程。 |
| Windows | 2 | [桌面桥接与侧栏](tests/test_desktop_protocol.py) 检查空目标、非法目标和 103 个离线界面场景。 |
| Windows | 1 | [权限与路径](tests/test_peer_permissions.py) 验证恢复时带 Windows 长路径前缀的实际回合记录。 |

两版均验证全新安装、重复安装、保护本地修改，以及从上个正式版 v1.5.8 / v2.2.8 和候选版 v1.6.0 / v2.2.10 升级。另在 Windows 验证了从同版本 DSH 候选包覆盖升级到正式附件。Codex Desktop 实测包含单目标派工、跨版本中断续审、两层原生助手与会话收尾。[宿主实测记录](README.md#版本验证) 分开列出各场景的证据。本次未重新实测 DSH Desktop 登录派工，未模拟断电。

## 2026-12-15 · Codex Team v1.6.0 与 DSH-Codex Task v2.2.10 候选包

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.6.0 | [dist/v1.6.0/codex-team.zip](dist/v1.6.0/codex-team.zip) | `a6a273a70a722f82848bdaf0c640744e2a2ad2c18410d3146816dc42845d7ad9` |
| DSH-Codex Task v2.2.10 | [dist/v2.2.10/dsh-codex-task.zip](dist/v2.2.10/dsh-codex-task.zip) | `d595bf5b53cca5837f723cc9f17b768e6a1c071a451a226fde185ba8f5c778c2` |

- V1 开发分工在提交请求前记录派工意图，收到启动回执后保存回合 ID。答复通过权限核验就单独保存。恢复时核对工作区、只读依赖、组员、权限与配置，按原派工标记查缺项。无法确认是否仍在运行时停止补派。
- 复用同一候选的已验证答复。组长确认进程已退出后可显式续跑，对已确认中断或停止的请求补派一次。保留缺答纠正、独立审批和旧事务恢复。实际执行失败或权限不符仍报错。
- V1 分开记录根会话和原生助手。支持多层归属、追加任务、迟到回合及未确认状态。开发运行可用 `--refresh-agents` 核查未决分支。宿主未提供证据的分支无法保证可见。未加入全树取消功能。
- V2 同步共享传输代码和说明，保留独立模型设置及恢复流程。V2 本轮验证范围为离线测试和安装升级。

## 2026-12-15 · Codex Team v1.5.9 与 DSH-Codex Task v2.2.9 候选包

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.9 | [dist/v1.5.9/codex-team.zip](dist/v1.5.9/codex-team.zip) | `5313fdfd304451f78133dd2d55b50b18d9ad1cdf0f43e014e83086b949a52c6b` |
| DSH-Codex Task v2.2.9 | [dist/v2.2.9/dsh-codex-task.zip](dist/v2.2.9/dsh-codex-task.zip) | `80aab08e0529d3e20d797838be2608f4fafe35a3dd3e6e142ea18ef77a6845ec` |

- V1 在关闭组员连接前保存完整互审回执与事务。收尾中断后，先用 `--status` 核对 `transaction_phase` 和原执行者状态。原进程退出后，用同一运行目录 `--resume`。写回仍核对候选、复核人、原文件身份和关键依赖。缺少事务时保留现场并交接。
- V1 新计划会拒绝放错层级的模型和思考强度，以及显式传入的空模型或强度。需要整组低强度时使用 `--effort low`。普通新任务仍默认 `gpt-6.3-astra / ultra`，续跑保留原设置。
- 测试收尾遇到无主写锁标记时，整批共用 6 秒等待预算，最多退避 14 次。遇到真实占用、置顶或无法确认归属时保留待处理状态。
- V2 同步共享文件和文档，保留独立的模型、派工和恢复策略。本轮未实测 DSH 桌面端。

## 2026-12-15 · Codex Team v1.5.8 与 DSH-Codex Task v2.2.8

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.8 | [codex-team.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.5.8/codex-team.zip) | `29a63131a9bfb30a625ac7328a29c315c5fd84ab4a4e6093378695f4b8958ef3` |
| DSH-Codex Task v2.2.8 | [dsh-codex-task.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v2.2.8/dsh-codex-task.zip) | `58bfd1d5604bfe2f03e171e71a4d730f929525a7c966e0713c4d369d7298dcb3` |

- V1 新建的子主会话统一默认使用 `gpt-6.3-astra / ultra`，个人和组级配置按字段生效。旧调研按已有配置版本恢复。缺少指定模型或强度时停止并报错。
- 主聊天使用 `:workspace` 且包含额外工作目录时，新建、恢复和每轮请求传入运行目录及已授权的范围，继续核对实际权限和审批策略。终端等能力仍取决于宿主服务。
- Windows 侧栏兼容分组行和聊天按钮行。归档前核对标题、列表和操作控件归属。清理时分别报告后台结果和已挂载侧栏的结果，复查过期凭据和短时写锁。
- 写回和安装恢复会保留外部删除或修改的现场，保护未确认归属的暂存文件。进程中断回归覆盖恢复和重复执行，未验证物理断电。
- 调研重新检查多层依赖的验收状态。单个历史查询异常时继续核实同批其他答复，保留原错误和未核验项。
- V2 同步共享模块，沿用原有模型档位。验证两版从前一版 ZIP 升级、重装及本地改动保护。本次 DSH 验证限于离线流程。

## 2026-12-12 · Codex Team v1.5.7 与 DSH-Codex Task v2.2.7

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.7 | [codex-team.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.5.7/codex-team.zip) | `c5a062c1900210354ceccdd596e7ddcd4ca50d0fec5c4bdb37eb81b76cbb35af` |
| DSH-Codex Task v2.2.7 | [dsh-codex-task.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v2.2.7/dsh-codex-task.zip) | `6f01c2e732a6b69669782214223f5b72b9f37988582825860e6d99529a0165a1` |

- Codex Team 新事务把原计划、完整提案、作者与复核人的对应关系、复核结果绑定到同一份摘要。恢复时记录不一致会停止写回。无法保存为 UTF-8 的答复由原组员在剩余次数内纠正。
- 中断后先核对已完成写入的文件，再继续后续文件。外部删除、原件备份丢失或暂存链接异常时保留冲突信息，避免误报提交或回滚成功。纯 LF 和纯 CRLF 文件沿用各自的换行约定。
- 宿主暂时未返回记录路径时，在原期限内重新查询。回合完成快照优先于较早的同类消息，异常回包不会抹掉其他组员已核实的答复。历史、模型和工具列表分页可识别循环游标。
- 调研路线等待整条依赖链复核通过。上游需要修订时，等待纠错的下游任务会释放共享资源。报告将未复核的提案标为等待复核，保留原始答复。某位组员失败后，可在原重连预算内找回同批已有答复，不重派失败任务。
- 任务板登记唤醒尝试时，同步核对收件会话、已读状态与暂停状态。已登记的通知仍可能送达。
- DSH-Codex Task 同步共享模块。安装升级验证从 v1.5.6 和 v2.2.6 开始，本轮协作流程采用离线模拟。

## 2026-12-11 · Codex Team v1.5.6 与 DSH-Codex Task v2.2.6

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.6 | [codex-team.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.5.6/codex-team.zip) | `745db4f3fdc667f007bdd61538a29e08cf34635a7d038d5dae0859a88ca6ced8` |
| DSH-Codex Task v2.2.6 | [dsh-codex-task.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v2.2.6/dsh-codex-task.zip) | `943994320ca4a04a2734090b4f9193eddb25bf4397d33c8014744d8d7e5c9633` |

- 多会话测试收尾会在返回前复查已完成的目标。等待父会话写锁期间若桌面重新写入子会话的目录记录，会按原凭据重新核验。无法确认或目标已置顶时保留 `pending`，不会重复调用删除命令。
- 整树预检发现置顶等其他阻塞条件时，保留等待时间给其他树。回执分别保留预检快照和最终结果，并将持锁进程信息记在对应的父会话下。
- 测试封存失败时，尽量将测试结果保存到原回执目录。`finish` 可保留已知的退出码或启动失败原因。缺少有效封存记录时不会执行清理。
- DSH 源码安装和 ZIP 构建共用明确的运行文件清单，排除本地调试脚本、笔记和旧插件副本。新包校验逐项核对文件名和内容，覆盖说明文档和随包测试。
- 发布只处理当前两版，创建前先检查两个标签及其对应安装包，重试时优先核对已有附件。历史发行版保持原样。
- 本轮采用离线模拟、解压包测试和从 v1.5.5、v2.2.5 升级的安装验证。上版 Codex Desktop 实测记录保留在下方。

## 2026-12-11 · Codex Team v1.5.5 与 DSH-Codex Task v2.2.5

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.5 | [codex-team.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.5.5/codex-team.zip) | `1949571d440da26f9c032ebbbbd2af94acdff77faea50d35ce0828130711a3a0` |
| DSH-Codex Task v2.2.5 | [dsh-codex-task.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v2.2.5/dsh-codex-task.zip) | `286b4887dde72be00931e630607edc73e208826cf9e551fd2c287b221a074eb9` |

- 一次性测试会话已结束且只有未报告持锁进程的写锁标记时，在有限预算内重新核验原封存树。持续占用、新活动或树归属变化仍保留待处理。
- 桌面目录和源记录均已清除、侧栏仍显示旧标题时，通过桌面原生「归档聊天」刷新经登记的测试条目，再复查项目列表和 Recents。
- Codex Desktop 实测由两个独立组员分工与互审，包含原生助手调用，项目测试 4 项通过。首次收尾发现测试主聊天的写锁由桌面宿主持有，释放后用原回执执行 `finish`，确认本轮 4 个会话记录均已清除，Recents 中无测试标题。重复 `finish` 复用了原测试证据。
- DSH 安装包同步共享清理工具。本次桌面实测覆盖 Codex Team。

## 2026-12-10 · Codex Team v1.5.4 与 DSH-Codex Task v2.2.4

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.4 | [codex-team.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.5.4/codex-team.zip) | `2bcd3b490662b1d110244b31deeff192ddce3a16a6a36edff44fd4ab7f10d517` |
| DSH-Codex Task v2.2.4 | [dsh-codex-task.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v2.2.4/dsh-codex-task.zip) | `9ee8893c06f92604b5f37b7844ca4f04fc997c644ecab920aafc994185d38411` |

升级时先备份自己改过的安装文件。将新包解压至已安装目录之外，运行对应的 `python -X utf8 scripts/install_codex.py` 或 `python -X utf8 scripts/install_dsh.py`。更新后请开启新聊天。旧版安装包和旧运行记录继续保留。

### 调研与交叉复核

- **报告与任务板一致**。连续被退回的最后一稿不会再显示为“采纳”。退回理由可以追溯，纠正成功的格式错误只保留在历史中。
- **中断与续跑**。同批有失败回合时，冷恢复可收回已完成的其他答复。终止批次不会通过重派补齐。汇总中断时保留已落盘的逐项报告路径。仅重试汇总时，按组员和根会话保留原模型及权限记录。
- **Codex Team**。每位作者至多提交两次。一人漏答不会消耗别人的修订机会。候选变化后重新核对整组，复核记录必须属于同一轮。
- **DSH-Codex Task**。调研汇总重试期间按原编号可查看运行状态。父子任务退出后，按原计划、任务板、组员、结论和报告核对完成状态。形似命令行选项的调研目标按原文处理。写回或恢复时核对独立复核意见，同一轮整批候选哈希只需计算一次。

### 文件写回及安装

- 两版在清理第一个备份前会检查全部可见结果和已分离的原文件，遇到编辑器继续写入旧文件时保留未清理的备份和用户修改。
- V1 用户清空优先配置中的自定义内容后，生成的分工块本身不会再遮住主配置。
- V2 统一源码与 ZIP 的运行模块，补齐缺包检查。仅清理旧清单中可核对且内容未变的 V1 专用脚本。无界面升级保留桌面仍在使用的插件，切回桌面后再清理。
- V2 保留 YAML 文档标记旁的注释。若已登记的桌面托管块被手动修改，安装器停止并提示先保留修改。

### 如何核验

相对 [080de1a](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/commit/080de1a2314341f0c7ff1b4ee7e8e626f46ae907) 新增 17 项 Python 回归。Linux 离线复测的源码结果为 250 项 Python 和 9 项 Node.js 通过，第二版独立解压后 87 项 Python 和 9 项 Node.js 通过。两组各跳过同一项 Windows 专用测试。原审查包 20 项全部通过。两版均验证全新安装、从上一版升级、重复安装、入口用法和本地修改保护。

[Windows 与 Linux 检查记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) 分别列出每次提交的结果。测试使用临时目录、模拟工作会话和本地子进程。没有调用已登录的模型服务或清理真实桌面会话。

### 维护者发布流程

运行 `python -B tools/publish_releases.py` 可离线核对计划发布的 ZIP、校验值及安装入口。普通推送只做检查。维护者确认发布清单后，在推往 `main` 的最后一条提交信息中显式加入 `[publish-packages]`，两个系统的检查通过后才会创建缺少的版本标签和 GitHub Release。发布脚本核对目标提交并重新下载附件验证 SHA-256，遇到冲突时保留已有标签和附件。后续版本应先更新脚本中的发布清单及构建工具中的版本号。

## 2026-12-10 · Codex Team v1.5.3 与 DSH-Codex Task v2.2.3

### 下载与升级

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.3 | [codex-team.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.5.3/codex-team.zip) | `2ada92206ee0abefd8d3f37fcc8a99ac9fab259c325164035c6d68d2425cbf0e` |
| DSH-Codex Task v2.2.3 | [dsh-codex-task.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v2.2.3/dsh-codex-task.zip) | `c7bc2ce73afd433548a8504a99739c9d0362e0b8918725fb85a565df382783a2` |

解压到已安装目录之外。在解压后的技能目录运行第一版的 `python -X utf8 scripts/install_codex.py` 或第二版的 `python -X utf8 scripts/install_dsh.py`，然后开启新聊天。若 DSH 仍保留旧工具定义，空闲时退出并重新打开应用。

**旧版 V1 用户请注意**。若曾修改已安装文件并在该目录内用旧版安装器重装，原始清单可能已经改变。升级前请备份本地修改。新版本无法追溯旧安装器已记录为基线的内容。

### Codex Team

- **安装与路由**（I01、I02）。原地重装校验安装清单，遇到内容不符或缺少基线时停止。删除分工规则后保留前后标题的换行。
- **复核中断**（V01）。补问缺答的复核者之前先保存有效意见。即使补问时断流，也能继续核对同一候选的拒绝理由。缺少批准的内容不会写入项目。
- **测试收尾**（C01、C02）。同一环境中的 DSH 工作会话不再进入 V1 的收尾清单。若专用 CLI 目录暂不可用，保留封存的测试退出码并标记待处理，原目录恢复后可再执行 `finish`。

### DSH-Codex Task

- **项目验收**（D01）。原生 `edit`、`write` 开始和结束时都会使先前及执行中的检查失效。请在最后一次写入后重跑验收。回执依据可观察到的工具事件，无法覆盖其他进程或任意 Shell 命令的写入。
- **中断恢复**（D02、D03）。启动部分成功时记录已启动的工作会话。父子运行均空闲后，根据计划、原始批准、事务和文件状态补齐父回执。仅查询状态不会重新写回项目。
- **取消与总时限**（D04、D05）。派工前取消不会启动任务。已启动后取消等待可按返回的 `run_id` 查询。无界面入口将 `--goal -` 等待输入的时间纳入总预算，超时保留失败记录。
- 无界面入口用于核验真实派工，要求出现 `codex_delegate`。单文件直接修改可使用普通 DSH 聊天。安装器会在改动配置前检查两项新增共享模块。详见[使用和恢复说明](references/dsh.md)。

### 两版共用的调研和文件写回

- **调研续跑**（R01、R02）。回执迟到时核对当前归属、尝试编号及依赖。前置任务撤回或变更时，旧答复只作历史记录。符合条件的已完成答复可继续使用，避免重复派工。
- **逐项报告与汇总**（R03、R04）。区分被退回的旧稿和当前提交。汇总前保存各路线的证据及复核结果。若汇总未通过校验，使用 `auto.py --resume DIR --retry-synthesis` 可额外执行一轮汇总，含一次纠正。原任务板缺失或未完成时停止。详见[状态与恢复](references/automatic.md#状态与恢复)。
- **写入和回滚**。两版共用事务流程，各自保留原有批准校验。冷恢复发现后续文件有冲突时，先保留整批备份，避免提前清理前面文件的原件。
- **互审上下文**。主审提案始终提供全文。对较大的关联提案先提供摘要、路径与哈希，复核者可用 `review_read` 分页读取原文。批准仍绑定完整候选。证据不足时应退回。

### 验证与复现

以 [b08d61d](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/tree/b08d61d543cc59fe4c63b5ef3d8af93b14c4e36b) 为比较基线。在 Linux、Python 3.12.16、Node.js 24.22.3 上运行离线测试。

| 检查范围 | 通过 | 跳过 | 失败 |
| --- | ---: | ---: | ---: |
| 源码 Python | 233 | 1 | 0 |
| 源码 Node.js | 9 | 0 | 0 |
| 第二版 ZIP 中的 Python | 78 | 1 | 0 |
| 第二版 ZIP 中的 Node.js | 9 | 0 | 0 |
| 独立审查用例与对照 | 20 | 0 | 0 |

各组有重叠。两次跳过均为同一个 Windows 专用路径测试。两版均在含中文和空格的临时路径中验证了全新安装、从 v1.5.2 和 v2.2.2 升级、重复安装、清单校验和本地修改保护。本次未连接已登录的 Codex 或 DSH 服务，未对实际桌面会话执行清理。

- 8 位作者各提交 20,000 个 ASCII 替换字符。首轮复核提示正文合计，V1 约从 57.7 万降至 19.8 万字符，V2 约从 130.9 万降至 19.5 万字符。路径长度影响结果。统计不含按需读取、后续轮次或服务端计费。
- 2 个模拟工作会话、128 条无交叉转交的路线。构建工作上下文时，`work_context` 内的 JSON 解码从 739,712 次降至 128 次。该指标只计算这个函数的直接调用。

在仓库根目录复跑测试、安装检查与基准。压缩包逐字节校验需使用一致的源码换行和压缩环境。

```sh
python -B -m unittest discover -s tests -v
node --test tests/test_dsh_native.cjs tests/test_abort.cjs
python -B tools/build_release.py --check
python -B tools/check_upgrade.py
python -B tools/measure_reviews.py
python -B tools/measure_research.py
```
