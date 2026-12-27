# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.24](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.24/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
| DeepSeek Harness | [DSH-Codex Task v2.2.34](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.34/dsh-codex-task.zip) | `python -X utf8 scripts/install_dsh.py` |

两版都需要 Python（建议 3.11 或更新）和已登录、支持 App Server 动态工具的 Codex CLI。第二行还需要配置好 DeepSeek Harness。

安装会登记自动分工规则。升级前备份本地改动，把新包解压到已安装目录以外，再执行同一条命令。完成后打开项目并新建聊天。DSH 用户先重启 DSH。

## 给一个目标试试

直接发送上面的例子，或换成你自己的需求。无需写计划、选人数或手动分配文件。

- **想明确叫团队协作**，在 Codex 里说“子主会话，帮我修好这个问题”。也可用 `$codex-team`。在 DSH 里用 `/dsh-codex-task`。
- **只想调查**，说“比较这几个方案，给出依据，先别改代码”。
- **中途断了**，回到原聊天说“检查上次进度，接着做”。如果原任务还在运行，先等它完成。

多会话会消耗额外额度。工作能拆开时，每批安排 2–8 位组员，各自起草，由另一人复核。主聊天负责在项目里跑测试。**文件已写入不代表测试已通过。** 要关闭 Codex 自动分工，可运行 `python -X utf8 scripts/install_codex.py --remove-routing`。

## 本次更新

- **首轮工具更齐全。** 宿主报告 MCP 正在启动时，组员先等一小段时间，同一批共享等待上限。离线服务不会无限拖住整队。
- **桌面工具随授权传递。** Codex Desktop 主聊天自动筛选当前可见的工具名，组员在新建和恢复时依照允许名单与禁用项使用。保留正常审批。内置浏览器、绑定画布和需要登录的服务仍受宿主限制。[工具范围](references/development.md#桌面工具传递)
- **实测多层 Hooks。** 通过独立组员、助手和下一级助手的真实回调核验启动、工具执行和结束等行为。技能不会替你信任新的 Hook。
- **DSH 减少无效派工。** 可分别验收的实现优先分给不同作者。把项目指令误填进任务文件时，在创建运行目录前指出问题。[DSH 说明](references/dsh.md#派工文件与工具权限)
- **Windows 收尾。** 按系统路径加载需要的 PowerShell 模块，保留 30 秒上限及原有侧栏身份检查。[一次性测试](references/test-cleanup.md)

[本版验收记录](references/verification.md#本版验收) · [更新范围与校验值](CHANGELOG.md#多层工具与桌面验收) · [上一版的提醒设置](references/development.md#组员完成提醒) · [按需查用量](references/development.md#可选用量统计)

### 大任务板和旧版回退

在大任务板上，用 `python scripts/board.py --db <任务板路径> page events --reverse --limit 64` 查看最新 64 条事件。也能按收件人或任务筛选，逐页读取公开快照。分页需要 Python 3.11 或更新版本。完整遍历期间若任务板发生变化，丢弃本次结果并重新开始。原有 `status` 和 `inbox` 仍可完整读取。

批量导出用 `page snapshot --stream`。已核验的 JSON 直接用于输出，减少重复编码。原文、全局约束、独立审阅和送达回执保持完整。本地用量统计默认关闭。

受保护的调研任务板经本版成功初始化后，旧程序写入发送意图时也会核对任务权限。若有未核清的启动回执，请用本版恢复并核实原回合，处理完再回退。单独安装新版不会扫描或改动旧任务板。

[分页命令与错误处理](references/workflow.md#大任务板的分页读取) · [分页实测与限制](references/stream-cost.md) · [用量开关与恢复](references/delivery-usage.md) · [上一版更新](CHANGELOG.md#组员提醒与回合核验)

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[十项验收与实测范围](references/verification.md#本版验收) · [查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
