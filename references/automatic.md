# 自动运行

入口使用 Python 3.8+ 标准库及已登录、支持 App Server 动态工具的本地 Codex CLI。在项目内以一次 `--goal` 调用即可启动。当前聊天也可以生成计划，从 `--plan` 入口直接安排路线。程序在本轮私有的标准输入输出连接上管理工作会话，无需配置端口。

## 具体计划

文件以 UTF-8 保存。`cwd` 相对计划文件所在目录解析，传 `--plan -` 从标准输入读取时，相对当前工作目录解析。任务可以独立认领。需要用到他人结论的任务用 `depends` 声明前置项。确有专门分工时可用 `assignee` 指定参与者，用 `resource` 数组登记互斥资源。

```json
{
  "cwd": ".",
  "goal": "根据本项目的需求和测量值选择方案。",
  "acceptance": "引用原始文件并交代采用或排除的原因。",
  "peers": [{"alias": "a", "title": "测量数据核算"}, {"alias": "b", "title": "需求条件核验"}],
  "routes": [
    {"id": "samples", "question": "测量数据支持哪些候选？", "deliverable": "可重算的指标", "acceptance": "列出文件及计算依据"},
    {"id": "criteria", "question": "原始需求给出了哪些硬性条件？", "deliverable": "条件清单", "acceptance": "每项引用来源"},
    {"id": "choice", "depends": ["samples", "criteria"], "question": "符合条件的候选中应选哪一个？", "deliverable": "决定和理由", "acceptance": "明确使用前两项证据"}
  ]
}
```

## V1 工作者配置

启动前逐人评估预计承担的调查和复核。`routine` 和 `standard` 默认用 `gpt-6.2-sol / ultra`，`complex` 和 `important` 默认用 `gpt-6.2-astra / ultra`。困难或重要的职责采用相应档位，同一批的其他职责各自选档。

- `--plan` 中用 `peers[].profile` 配置个人，例如 `{"difficulty":"important"}`。需要指定某条路线的执行者时，在 `routes[].assignee` 填对应的参与者别名。独立复核由任务板分配。
- `--goal` 中用 `--peer-profiles` 传入 JSON 数组，按 `a`、`b` 等参与者别名顺序排列，长度与参与者人数相同。例如默认两人时，`[{"difficulty":"important"}, {}]` 给 `a` 指定重要档，`b` 沿用组级设置。目标模式的规划会话使用组级设置。
- 整组同档时可在计划顶层的 `profile` 指定，或用 `--difficulty` 选择 `routine`、`standard`、`complex` 或 `important`。同一字段按个人 `profile`、命令行组级设置、计划顶层 `profile` 的顺序取值。`difficulty` 只为未显式指定的 `model` 和 `effort` 提供默认值。组级模型和思考强度可以分别用 `--model` 和 `--effort` 指定。模型或思考强度不可用时报告错误。发起聊天继续使用自己的模型。

## 状态与恢复

- 每次新的 `--goal` 或 `--plan` 都创建独立记录。即使目标文字相同，也会针对当前项目重新核查。`--resume` 针对一次指定运行。已完成任务返回带有 `historical: true` 的历史结果。
- 默认运行记录在 `$CODEX_HOME/coordination-runs` 或用户目录下的 `.codex/coordination-runs`。`--runs-root` 可选择本轮的记录父目录。`report.md` 是便于阅读的结论，`result.json` 保留逐项证据、复核和会话标识，`board.sqlite3` 保存分工与投递记录。
- 先用 `python -X utf8 $entry --status $run` 读取已有运行的本地状态。确认原启动器已退出且需要继续同一轮时，用 `python -X utf8 $entry --resume $run`。每次调用默认预算为 1800 秒，可用 `--timeout 秒数` 调整。同一轮由一个启动器持有运行锁。
- 工作回执到达时若租约已过期，执行器会核对原负责人、尝试编号、前置状态和输入版本。仍有效的答复可以继续使用。前置项被退回时，下游等待新的批准。失败报告将历史退回原因与当前版本分开。
- 所有路线通过后，程序先写入逐项报告，状态为 `synthesis_pending`。若汇总和一次纠正都未通过校验，状态为 `synthesis_failed`，普通续跑只读取现有结果。确认需要再生成结论时，运行 `python -X utf8 $entry --resume $run --retry-synthesis`。同一轮仅可追加一轮汇总，含一次纠正。保留原任务板和计划，已完成的路线无需重派。
- 规划或综合续跑时复用已完成且有效的历史答复。历史回合仍记为进行中且宿主确认已停止时，使用该阶段剩余的纠正机会。回合仍在运行或存活状态未知时，在本次调用的剩余预算内继续查询。
- 宿主明确报告 `failed` 或 `interrupted` 时，本轮以 `peer_failed` 结束。已收到且通过格式和证据检查的其他答复保存在结果和任务板中。`--resume` 读取该失败及已收录的内容，同一轮不会重新派发失败回合。
- 直接运行 `scripts/auto.py` 新建 V1 调研时，成员可在宿主允许时使用原生助手。DSH 原生入口按其发起聊天的有效权限运行，沿用 V2 档位。直接调用 Python 的 `auto.main()` 时默认沿用隔离模式，`routine` 为 `gpt-6.2-sol / medium`。续跑沿用 `request.json` 保存的模式和工作者设置。缺少 `team_members` 的早期记录按隔离模式续跑。
- 查询运行的 `--status` 会显示等待主聊天处理的 `requests`。V1 的回复方式见[宿主权限与交互请求](development.md#宿主权限与交互请求)，V2 由 DSH 原生工具转交。
- 团队调研或复核使用助手时，只在相应的 `findings` 或 `note` 简记实际角色、可见的助手标识、自行核对的关键证据和未决项。规划与汇总按各自的 JSON 结构提交。
- 状态为 `blocked` 时查看各路线的退回理由和缺失证据。由当前聊天在授权范围内补足证据或修正计划后重新验证。无新证据的重复运行不会解决实质性分歧。项目变动后希望获得新结论时，发起新运行。
- 一轮至多 128 条路线。每次回执的 `inputs_used` 必须准确覆盖收到的全部不同来源，最多 127 条。路线的 `adopt`、`exclude`、`uncertain` 会随证据传至下游、独立复核和报告。早期记录缺字段时显示为未知。
- 正式复核要求修订后，即使原转交证据被撤回，仍需独立复核新版本。已通过的版本收到新证据或发现证据撤回时，原批准失效。同一候选和证据组合反复答复失败才消耗其重试机会。
- V1 组员使用 Codex 宿主配置中的工具，在分配到的空间运行会写文件的实验。项目内的辅助读取工具支持分页和 UTF-8 或带字节序标记的 UTF-16，单文件最多 8 MiB。现有隔离模式由其入口保留。
