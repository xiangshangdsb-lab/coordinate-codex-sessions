# Codex Team

在项目里说清想要的结果，主聊天负责分工、互审和测试。简单问题可以直接回答。

> 修好重复提交订单的问题。用户连点两次也只能生成一单。补上测试，跑完告诉我结果。

## 安装

**平时用 Codex，就选第一行。** 两个包独立使用，下面提供正式版下载。[正式发布记录](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases)

| 从哪里发任务 | 下载 | 解压后在含 `scripts` 的文件夹中执行 |
| --- | --- | --- |
| Codex | [Codex Team v1.6.7](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v1.6.7/codex-team.zip) | `python -X utf8 scripts/install_codex.py` |
| DeepSeek Harness | [DSH-Codex Task v2.2.17](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/releases/download/v2.2.17/dsh-codex-task.zip) | `python -X utf8 scripts/install_dsh.py` |

两版都需要 Python（建议 3.11 或更新）和已登录、支持 App Server 动态工具的 Codex CLI。第二行还需要配置好 DeepSeek Harness。

安装会登记自动分工规则。升级前备份本地改动，把新包解压到已安装目录以外，再执行同一条命令。完成后打开项目并新建聊天。DSH 用户先重启 DSH。

## 给一个目标试试

直接发送上面的例子，或换成你自己的需求。无需写计划、选人数或手动分配文件。

- **想明确叫团队协作**，在 Codex 里说“子主会话，帮我修好这个问题”。也可用 `$codex-team`。在 DSH 里用 `/dsh-codex-task`。
- **只想调查**，说“比较这几个方案，给出依据，先别改代码”。
- **中途断了**，回到原聊天说“检查上次进度，接着做”。如果原任务还在运行，先等它完成。

多会话会消耗额外额度。工作能拆开时，每批安排 2–8 位组员，各自起草，由另一人复核。主聊天负责在项目里跑测试。**文件已写入不代表测试已通过。** 要关闭 Codex 自动分工，可运行 `python -X utf8 scripts/install_codex.py --remove-routing`。

## 仓库更新

[Codex Team v1.6.8](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/raw/refs/heads/main/dist/v1.6.8/codex-team.zip) 和 [DSH-Codex Task v2.2.18](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/raw/refs/heads/main/dist/v2.2.18/dsh-codex-task.zip) 是主分支构建，使用上方同一安装命令。多人互审可按需读取其他独立任务的长改动，调研减少了重复查询，安装器会识别更多形式的重复插件配置。[用量与测试范围](CHANGELOG.md#多人互审与调研调度)

## 正式版更新

这次精简了组员收到的任务说明，减少重复计算。Codex 可以区分准备改动、互审和等待确认。写入失败时能看出改动是否已撤回。DSH 能跟踪调研进度，续跑时会找到当前需要回答的问题。

[更新细节与校验值](CHANGELOG.md) · [安装、升级与恢复](references/guide.md) · [开发分工](references/development.md) · [调研](references/automatic.md) · [DSH 使用说明](references/dsh.md)

## 版本验证

[查看自动测试](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/actions/workflows/verify.yml) · [本地复验与历史桌面实测](references/verification.md) · [测试会话清理](references/test-cleanup.md)
