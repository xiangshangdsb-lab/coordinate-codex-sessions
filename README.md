# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.10](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.10/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
| DeepSeek Harness | [DSH-Codex Task v2.2.20](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.20/dsh-codex-task.zip) | `python -X utf8 scripts/install_dsh.py` |

两版都需要 Python（建议 3.11 或更新）和已登录、支持 App Server 动态工具的 Codex CLI。第二行还需要配置好 DeepSeek Harness。

安装会登记自动分工规则。升级前备份本地改动，把新包解压到已安装目录以外，再执行同一条命令。完成后打开项目并新建聊天。DSH 用户先重启 DSH。

## 给一个目标试试

直接发送上面的例子，或换成你自己的需求。无需写计划、选人数或手动分配文件。

- **想明确叫团队协作**，在 Codex 里说“子主会话，帮我修好这个问题”。也可用 `$codex-team`。在 DSH 里用 `/dsh-codex-task`。
- **只想调查**，说“比较这几个方案，给出依据，先别改代码”。
- **中途断了**，回到原聊天说“检查上次进度，接着做”。如果原任务还在运行，先等它完成。

多会话会消耗额外额度。工作能拆开时，每批安排 2–8 位组员，各自起草，由另一人复核。主聊天负责在项目里跑测试。**文件已写入不代表测试已通过。** 要关闭 Codex 自动分工，可运行 `python -X utf8 scripts/install_codex.py --remove-routing`。

## 本次更新

断线恢复后，确认仍在运行的调研任务会继续等待原结果，不再误判为通信异常。读取大文件的一小段时减少额外内存分配，仍校验整份文件。DSH 中途退出后，可以找回子任务已保存的失败原因和复核记录。

上一轮的精简复核输入、批量状态查询和减少重复确认读取均已包含。模型设置、独立互审和写入前后的文件核验保持原有要求。测量与验收范围见[本次更新记录](CHANGELOG.md#长任务恢复与文件读取)。

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
