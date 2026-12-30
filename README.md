# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.42](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.42/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
| DeepSeek Harness | [DSH-Codex Task v2.2.34](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.34/dsh-codex-task.zip) | `python -X utf8 scripts/install_dsh.py` |

两版都需要 Python（建议 3.11 或更新）和已登录、支持 App Server 动态工具的 Codex CLI。第二行还需要配置好 DeepSeek Harness。

安装会登记自动分工规则。升级前备份本地改动，把新包解压到已安装目录以外，再执行同一条命令。完成后打开项目并新建聊天。DSH 用户先重启 DSH。

## 给一个目标试试

直接发送上面的例子，或换成你自己的需求。无需写计划、选人数或手动分配文件。

- **想明确叫团队协作**，在 Codex 里说“子主会话，帮我修好这个问题”。也可用 `$codex-team`。在 DSH 里用 `/dsh-codex-task`。
- **只想调查**，说“比较这几个方案，给出依据，先别改代码”。
- **中途断了**，回到原聊天说“检查上次进度，接着做”。如果原任务还在运行，先等它完成。

多会话会消耗额外额度。可独立验收的开发任务分给至少两个独立根会话，各自起草，交给另一个根复核。主聊天负责在项目里跑测试。**文件已写入不代表测试已通过。** 要关闭 Codex 自动分工，可运行 `python -X utf8 scripts/install_codex.py --remove-routing`。

## 本次更新

**Codex Team v1.6.42 在第一次派工前核对 Comfy Cloud 等已启用服务。** 创建和恢复都按会话逐一确认连接和所需工具名。遇到重连只重查失效的服务。组长能继续处理审批和其他组员的进度。

- 九名开发组员均在**首轮**调用了 Comfy Cloud。另用九个新桌面会话在各自唯一的业务回合内调用了画布 JS 和 Comfy Cloud。两个入口的工具清单有差异。
- **完成提醒由组长统一处理。** 只确认刚核验的组员结果，桌面专员按本次发送回执同步侧栏。实测九个已交付会话从 9 个未读变为 0 个，刷新后仍为 0。保留用户手动未读、异常、审批和主聊天提醒。
- Windows 上遇到大型插件目录时，协调器会错开启动和集中返回文件的时机。保留分工数量、模型、思考强度、工具和独立复核。

本轮同条件九人实测，进程树私有提交采样峰值从 4,702.9 MiB 降至 3,001.6 MiB。用时从 134.97 秒增至 176.52 秒。新版仍比上次未逐人调用服务的历史记录高 199.1 MiB。两版的开发和复核均达到九人并行。

[本版测试与限制](references/first-turn-tools.md) · [使用和恢复](references/development.md#桌面工具传递) · [更新记录与校验值](CHANGELOG.md#首轮工具和组员已读) · [上版内存实测](references/startup-memory.md)

## 组织较大的团队

V1 支持按需增加独立组员和路线。九个开发根起，使用[任务目录](references/development.md#任务目录)补读完整分工和提案。大量会话同时加载工具会占用内存和额度。先做小批验证，再按实际资源扩大。[目录开销和模拟规模测试](references/parallel-catalog.md)

**混合依赖派工。** 一批十项中，互不依赖的任务一起发，依赖新接口的任务收到上游完整提案后再开始。上游被退回时，只重做受影响的分支，整批重新互审。共享只读资料无需反复转发各分支原文。[示例和兼容范围](references/development.md#混合依赖与交接)

**宿主预检。** 在解压目录运行 `python -B scripts/develop.py --workspace . --probe-host`，默认不启动服务或业务回合。可切换到本机协议导出，或在获授权的本机查询模型及权限配置目录。探测不授予派工权限。[入口、阻塞原因与恢复](references/development.md#宿主预检) · [两任务小批次验收](references/verification.md#探测与小批次验收)

调研默认两人，按需用 `--peers` 扩大。创建根时中断，状态里能看到已确认数量和未确认任务。模型改派、完成回执带错误或回合编号跨批复用时，相关答复不再计入批准。

> 子主会话。给十个独立的导出模块分别补边界测试。先用两个模块确认所需工具和权限都可用，再处理其余模块。每人只改自己的测试文件，互审后由主聊天跑全套测试。

- **派工前** 先检查整批模型和思考强度。九项起还需核实协调者当轮授权、工作区与根身份。工具需要逐根确认，不能靠提升权限补齐。
- **复核时** 保留共同要求、主审任务和相关证据。无直接依赖的任务可只显示摘要，需要时按索引读取完整要求与提案。
- **恢复时** 发送确认丢失会触发历史核对。派工正文变化、回合错误或状态不明时，保留证据并停止自动补发。

回退到 v1.6.38 或更早版本之前，先完成新版目录任务和超出旧版规模的调研。

[桌面专员用法](references/desktop-tools.md) · [组员提醒](references/development.md#组员完成提醒) · [用量记录](references/development.md#可选用量统计)

### 大任务板和旧版回退

在大任务板上，用 `python scripts/board.py --db <任务板路径> page events --reverse --limit 64` 查看最新 64 条事件。也能按收件人或任务筛选，逐页读取公开快照。分页需要 Python 3.11 或更新版本。完整遍历期间若任务板发生变化，丢弃本次结果并重新开始。原有 `status` 和 `inbox` 仍可完整读取。

批量导出用 `page snapshot --stream`。已核验的 JSON 直接用于输出，减少重复编码。原文、全局约束、独立审阅和送达回执保持完整。本地用量统计默认关闭。

受保护的调研任务板经本版成功初始化后，旧程序写入发送意图时也会核对任务权限。若有未核清的启动回执，请用本版恢复并核实原回合，处理完再回退。单独安装新版不会扫描或改动旧任务板。

[分页命令与错误处理](references/workflow.md#大任务板的分页读取) · [分页实测与限制](references/stream-cost.md) · [用量开关与恢复](references/delivery-usage.md) · [上一版更新](CHANGELOG.md#多层工具与桌面验收)

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[验收与实测范围](references/first-turn-tools.md) · [查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
