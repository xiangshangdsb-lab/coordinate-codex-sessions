# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.23](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.23/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
| DeepSeek Harness | [DSH-Codex Task v2.2.33](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.33/dsh-codex-task.zip) | `python -X utf8 scripts/install_dsh.py` |

两版都需要 Python（建议 3.11 或更新）和已登录、支持 App Server 动态工具的 Codex CLI。第二行还需要配置好 DeepSeek Harness。

安装会登记自动分工规则。升级前备份本地改动，把新包解压到已安装目录以外，再执行同一条命令。完成后打开项目并新建聊天。DSH 用户先重启 DSH。

## 给一个目标试试

直接发送上面的例子，或换成你自己的需求。无需写计划、选人数或手动分配文件。

- **想明确叫团队协作**，在 Codex 里说“子主会话，帮我修好这个问题”。也可用 `$codex-team`。在 DSH 里用 `/dsh-codex-task`。
- **只想调查**，说“比较这几个方案，给出依据，先别改代码”。
- **中途断了**，回到原聊天说“检查上次进度，接着做”。如果原任务还在运行，先等它完成。

多会话会消耗额外额度。工作能拆开时，每批安排 2–8 位组员，各自起草，由另一人复核。主聊天负责在项目里跑测试。**文件已写入不代表测试已通过。** 要关闭 Codex 自动分工，可运行 `python -X utf8 scripts/install_codex.py --remove-routing`。

## 本次更新

- **工具权限随发起方走。** 组员和原生助手可以使用宿主已启用的联网搜索、浏览、MCP、Skills、应用、插件、Hooks、终端、代码与文件工具。新建或恢复时，如果宿主报告仅能使用动态工具，协调器会报告错误。保留用户禁用项、账号要求和正常审批。[核验范围](references/development.md#宿主权限与交互请求)
- **减少重复派工。** 作者明确说明缺少关键条件时，协调器保留其他提案，把缺口交给组长。漏答仍会定向补问。复查原生助手时，沿父链继续检查刚发现的下一层。
- **减少组员的蓝点。** 已读通知稍晚到达也能处理。冲突答复、手动未读、审批和异常继续保留。[提醒范围与恢复设置](references/development.md#组员完成提醒)
- **按需查用量。** 支持按本回合的独立响应对账，跨来源去重。默认关闭，只报告可核实的小计。[启用方法与限制](references/development.md#可选用量统计)
- **完善 Windows 收尾。** 处理被遮挡窗口的侧栏更新延迟。DSH 安装包也带上了核验“最近”所需的脚本。

[本版验收记录](references/verification.md#本版验收) · [更新范围与校验值](CHANGELOG.md#工具权限与协作验收)

### 大任务板和旧版回退

在大任务板上，用 `python scripts/board.py --db <任务板路径> page events --reverse --limit 64` 查看最新 64 条事件。也能按收件人或任务筛选，逐页读取公开快照。分页需要 Python 3.11 或更新版本。完整遍历期间若任务板发生变化，丢弃本次结果并重新开始。原有 `status` 和 `inbox` 仍可完整读取。

批量导出用 `page snapshot --stream`。已核验的 JSON 直接用于输出，减少重复编码。原文、全局约束、独立审阅和送达回执保持完整。本地用量统计默认关闭。

受保护的调研任务板经本版成功初始化后，旧程序写入发送意图时也会核对任务权限。若有未核清的启动回执，请用本版恢复并核实原回合，处理完再回退。单独安装新版不会扫描或改动旧任务板。

[分页命令与错误处理](references/workflow.md#大任务板的分页读取) · [分页实测与限制](references/stream-cost.md) · [用量开关与恢复](references/delivery-usage.md) · [上一版更新](CHANGELOG.md#组员提醒与回合核验)

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[十项验收与实测范围](references/verification.md#本版验收) · [查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
