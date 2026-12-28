# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.26](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.26/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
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

**Codex Team v1.6.26 支持从 Space 官网独立复核已保存的文档。** 把文档链接发给主聊天，再说明要核对什么。

> 请让独立组员和两层原生助手依次打开这份幻灯片，各自读出第一页的条目和顺序，再比较结果。只读，不要修改。

- **官网核验** `space_web` 使用已登录的浏览器扩展。最终安装包冷启动复验时，三层读到相同的七项和顺序，24 次浏览器调用全部成功。此前部分修改轮出现超时，仍记为未验证。写入需要另行授权。
- **桌面原生工具** 指定原生工具时不会自动改走官网。Windows 遇到 `OPEN_FAILED` 或 `configure_outputs` 可先用 `scripts/artifact_paths.py` 只读检查目录冲突。完整重启后的在线回调和原生白板编辑尚未验证。
- **可选 Google Stitch** 本机配置密钥后，三层均通过只读检查。安装器不要求 Stitch 账号，也不创建或分发密钥。

这次只发布 Codex Team。DSH-Codex Task 仍是 v2.2.34。两版均保留现有模型策略。

[桌面专员用法](references/desktop-tools.md) · [本版验收](references/verification.md#本版验收) · [版本与校验值](CHANGELOG.md#在线文档核验) · [组员提醒](references/development.md#组员完成提醒) · [用量记录](references/development.md#可选用量统计)

### 大任务板和旧版回退

在大任务板上，用 `python scripts/board.py --db <任务板路径> page events --reverse --limit 64` 查看最新 64 条事件。也能按收件人或任务筛选，逐页读取公开快照。分页需要 Python 3.11 或更新版本。完整遍历期间若任务板发生变化，丢弃本次结果并重新开始。原有 `status` 和 `inbox` 仍可完整读取。

批量导出用 `page snapshot --stream`。已核验的 JSON 直接用于输出，减少重复编码。原文、全局约束、独立审阅和送达回执保持完整。本地用量统计默认关闭。

受保护的调研任务板经本版成功初始化后，旧程序写入发送意图时也会核对任务权限。若有未核清的启动回执，请用本版恢复并核实原回合，处理完再回退。单独安装新版不会扫描或改动旧任务板。

[分页命令与错误处理](references/workflow.md#大任务板的分页读取) · [分页实测与限制](references/stream-cost.md) · [用量开关与恢复](references/delivery-usage.md) · [上一版更新](CHANGELOG.md#多层工具与桌面验收)

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[验收与实测范围](references/verification.md#本版验收) · [查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
