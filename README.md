# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.39](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.39/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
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

**Codex Team v1.6.39 支持按需扩大子主会话规模。** V1 移除开发 10 个根、调研 8 人和 128 条路线的固定上限。实际并发取决于宿主、额度和任务依赖。九个根起，开发任务使用[按需读取的目录](references/development.md#任务目录)。十个独立任务的初始提示与输出格式从 13,505 降到 10,731 个参考 token，减少 20.5%。全员补读目录可能抵消收益。11 人独立调研的模拟派工从三批减到两批。128 项模拟开发在复核中断后仅补发剩余 64 项。[实测与限制](references/parallel-catalog.md)

**混合依赖派工。** 一批十项中，互不依赖的任务一起发，依赖新接口的任务收到上游完整提案后再开始。上游被退回时，只重做受影响的分支，整批重新互审。共享只读资料无需反复转发各分支原文。[示例和兼容范围](references/development.md#混合依赖与交接)

**宿主预检。** 在解压目录运行 `python -B scripts/develop.py --workspace . --probe-host`，默认不启动服务或业务回合。可切换到本机协议导出，或在获授权的本机查询模型及权限配置目录。探测不授予派工权限。[入口、阻塞原因与恢复](references/development.md#宿主预检) · [两任务小批次验收](references/verification.md#探测与小批次验收)

调研默认两人，按需用 `--peers` 扩大。创建根时中断，状态里能看到已确认数量和未确认任务。模型改派、完成回执带错误或回合编号跨批复用时，相关答复不再计入批准。

> 子主会话。给十个独立的导出模块分别补边界测试。先用两个模块确认所需工具和权限都可用，再处理其余模块。每人只改自己的测试文件，互审后由主聊天跑全套测试。

- **派工前** 先检查整批模型和思考强度。九项起还需核实协调者当轮授权、工作区与根身份。工具需要逐根确认，不能靠提升权限补齐。
- **复核时** 保留共同要求、主审任务和相关证据。无直接依赖的任务可只显示摘要，需要时按索引读取完整要求与提案。
- **恢复时** 发送确认丢失会触发历史核对。派工正文变化、回合错误或状态不明时，保留证据并停止自动补发。

本次测试使用模拟宿主，真实并发、用量和任务质量未测。回退前先完成新版目录任务和超出旧版规模的调研。DSH-Codex Task 仍为 v2.2.34，安装包不变。

[桌面专员用法](references/desktop-tools.md) · [本版验收](references/parallel-catalog.md) · [版本与校验值](CHANGELOG.md#按需读取任务与并行互审) · [组员提醒](references/development.md#组员完成提醒) · [用量记录](references/development.md#可选用量统计)

### 大任务板和旧版回退

在大任务板上，用 `python scripts/board.py --db <任务板路径> page events --reverse --limit 64` 查看最新 64 条事件。也能按收件人或任务筛选，逐页读取公开快照。分页需要 Python 3.11 或更新版本。完整遍历期间若任务板发生变化，丢弃本次结果并重新开始。原有 `status` 和 `inbox` 仍可完整读取。

批量导出用 `page snapshot --stream`。已核验的 JSON 直接用于输出，减少重复编码。原文、全局约束、独立审阅和送达回执保持完整。本地用量统计默认关闭。

受保护的调研任务板经本版成功初始化后，旧程序写入发送意图时也会核对任务权限。若有未核清的启动回执，请用本版恢复并核实原回合，处理完再回退。单独安装新版不会扫描或改动旧任务板。

[分页命令与错误处理](references/workflow.md#大任务板的分页读取) · [分页实测与限制](references/stream-cost.md) · [用量开关与恢复](references/delivery-usage.md) · [上一版更新](CHANGELOG.md#多层工具与桌面验收)

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[验收与实测范围](references/parallel-catalog.md) · [查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
