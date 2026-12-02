# 用 DSH 指挥 Codex

DSH 负责理解目标、安排分工和验收。它通过原生工具 `codex_delegate` 把任务交给本机 Codex，获取独立会话的回执，在项目中运行用户要求的测试。每轮任务从一条自然语言请求开始。需要安装 Python、能独立工作的 Codex CLI，以及具备可用模型的 DeepSeek Harness；请从具体项目目录启动。

## 安装和首次使用

在下载或克隆的技能源码目录执行一次：

```sh
python -X utf8 scripts/install_dsh.py
```

安装器把 DSH 版本写入 `$DSH_HOME/skills/coordinate-codex-sessions`，未设置 `DSH_HOME` 时使用 `~/.dsh`。它在 Desktop profile 附加一个标记清楚的 Cordis 配置块，为当前 DSH 聊天注册工具。支持 profile 热加载的 Desktop 会自动识别该项。已有本地同名技能或经过手工修改的文件会得到具体提示。

在 DSH 项目聊天中直接说：

> 让两个独立 Codex 会话一起修复订单金额舍入和库存下界。各自负责一个模块，互审改动，最后由你运行现有测试并告诉我结果。

也可以使用 DSH 的显式调用方式，以 `/coordinate-codex-sessions` 开头。分析任务可以指定「三个会话调查十条路线」。

## 无界面入口

在同一份源码中调用下面的命令。脚本将目标送入真实 DSH headless 会话，等待 DSH 调用 Codex、读回结果，并收集运行记录。工作区路径可以是相对路径或绝对路径。

```sh
python -X utf8 scripts/dsh_headless.py --workspace ./my-project --goal "让两个 Codex 会话分别修复计价和库存模块，然后运行现有测试"
```

`--account` 使用 DSH 内置的 DeepSeek 账号服务和现有登录。默认先尝试当前 headless 模型配置；如果 DSH 在调用任何工具前明确返回缺少凭据，启动器可自动用现有账号再试一次。账户覆盖配置仅作用于这次进程。私有运行记录可以通过 `--runs-root` 放到项目外的指定目录。只需 headless 的环境可在初次安装时添加 `--headless-only`。

需要直接接入 DSH 命令行或排查启动问题时，安装结果的 `native_overlay` 给出了完整配置路径。在项目目录运行下列命令，从标准输入传入 UTF-8 任务并结束输入。现有账号模式可再加 `--patch` 并传入已安装技能的 `references/dsh-account.yml`。

```sh
dsh --profile headless --patch "/path/to/installed-skill/integrations/dsh/native.yml" --json -
```

## 工作范围与回执

- **开发。** DSH 指定 2–8 份各自独占的文件清单，并行工作会话提出具体文本编辑。另一位工作会话复核后，执行器检查文件基线并将编辑写入原项目。新的工作波次可按依赖顺序继续。`applied` 表示文件已写入。测试是否通过，请查看 DSH 随后实际执行的命令和退出码。
- **调研。** DSH 提交目标、会话数和可选路线数。工作会话使用共享任务板交换证据、交叉验收，形成总结和未验证项。
- **查询。** DSH 在同一聊天中传入 `run_id` 追踪已发出的工作。运行记录按 DSH 聊天隔离，包含 Codex 会话标识和最终结果。工具的项目范围取自 DSH 自身的会话策略。在只读聊天中可使用调研模式。
- **环境。** 关闭界面或结束一次轮询可能会留下已启动的有时限工作。在同一 DSH 聊天中查询原 `run_id` 可以核对最终回执。模型服务失联、未登录、项目访问被拒或测试环境缺失时，结果会标注失败或尚未验收的部分。

无界面入口将 `session.json` 写入本轮记录目录。`delegation_verified` 表示已经核对 DSH 工具调用和独立会话回执。对代码修改，`verification: recorded_project_checks_passed` 表示最后一批改动写回后，识别到了 DSH 在 shell 中实际执行的检查及成功退出码；`no_project_test_exit_recorded` 表示缺少可机器核验的测试退出码。项目的详细检查结果保留在 DSH 答复中。开发运行的私有目录包含源文件改动前后的内容，可据此复查或恢复。
