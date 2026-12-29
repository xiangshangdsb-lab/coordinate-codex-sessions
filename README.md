# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.27](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.27/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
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

**Codex Team v1.6.27 可以核验原生在线幻灯片的读写。** 把文档链接发给主聊天，并说明可修改的范围。

> 子主会话。请在这份测试幻灯片上，让主聊天、独立组员和两级原生助手依次读出已有记录，各加一行并回读。最后重新打开核对全部四行。另请每个人各自检查 Stitch 连接。

- **原生读写** 每个参与者在自己的聊天中连接同一文档。只读用 `space_slides`，授权写入用 `space_slides_edit`。写入者先读取，再提交和回读，确认内容后交接。主聊天还要核对最后保存的文档。
- **实测范围** Windows 桌面原生 Slides 四层各提交一次，云端版本从 0 升到 4，主聊天重新连接并渲染后确认四项齐全。验收账号没有新建 Canvas 自由白板的入口，白板编辑尚未验证。
- **可选 Stitch** 四层各实调两个只读接口，8 次全部成功。安装器不要求 Stitch 账号，不创建或分发密钥。
- **恢复与清理** Windows 可用 `scripts/artifact_paths.py` 只读检查目录。队列的版本号与待处理消息分开识别，保留真实待办。一次隔离派工未返回，未计入成功结果。

原有官网核验 `space_web` 继续可用。两版沿用现有模型策略。DSH-Codex Task 保持 v2.2.34，发布包不变。

[桌面专员用法](references/desktop-tools.md) · [本版验收](references/verification.md#本版验收) · [版本与校验值](CHANGELOG.md#原生在线幻灯片与-stitch) · [组员提醒](references/development.md#组员完成提醒) · [用量记录](references/development.md#可选用量统计)

### 大任务板和旧版回退

在大任务板上，用 `python scripts/board.py --db <任务板路径> page events --reverse --limit 64` 查看最新 64 条事件。也能按收件人或任务筛选，逐页读取公开快照。分页需要 Python 3.11 或更新版本。完整遍历期间若任务板发生变化，丢弃本次结果并重新开始。原有 `status` 和 `inbox` 仍可完整读取。

批量导出用 `page snapshot --stream`。已核验的 JSON 直接用于输出，减少重复编码。原文、全局约束、独立审阅和送达回执保持完整。本地用量统计默认关闭。

受保护的调研任务板经本版成功初始化后，旧程序写入发送意图时也会核对任务权限。若有未核清的启动回执，请用本版恢复并核实原回合，处理完再回退。单独安装新版不会扫描或改动旧任务板。

[分页命令与错误处理](references/workflow.md#大任务板的分页读取) · [分页实测与限制](references/stream-cost.md) · [用量开关与恢复](references/delivery-usage.md) · [上一版更新](CHANGELOG.md#多层工具与桌面验收)

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[验收与实测范围](references/verification.md#本版验收) · [查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
