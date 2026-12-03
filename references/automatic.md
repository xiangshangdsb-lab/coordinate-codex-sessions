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

## 状态与恢复

- 每次新的 `--goal` 或 `--plan` 都创建独立记录。即使目标文字相同，也会针对当前项目重新核查。`--resume` 针对一次指定运行。已完成任务返回带有 `historical: true` 的历史结果。
- 默认运行记录在 `$CODEX_HOME/coordination-runs` 或用户目录下的 `.codex/coordination-runs`。`--runs-root` 可选择本轮的记录父目录。`report.md` 是便于阅读的结论，`result.json` 保留逐项证据、复核和会话标识，`board.sqlite3` 保存分工与投递记录。
- `python -X utf8 $entry --status $run` 在本地查询状态。`python -X utf8 $entry --resume $run` 接续中断的原任务。每次调用默认预算为 1800 秒，可用 `--timeout 秒数` 调整。并发恢复同一任务时，第二次调用会返回正在运行。
- 状态为 `blocked` 时查看各路线的退回理由和缺失证据。由当前聊天在授权范围内补足证据或修正计划后重新验证。无新证据的重复运行不会解决实质性分歧。项目变动后希望获得新结论时，发起新运行。
- 新建工作会话默认使用 `gpt-6.2-sol / ultra`。`--model` 与 `--effort` 可分别指定，`--difficulty routine|standard|complex` 可按任务难度选择。计划中的顶层 `profile` 及每位参与者的 `profile` 同样可用。续跑保留原运行的设置。发起聊天继续使用自己的模型。Windows 下优先使用内建文件工具，可以分页列目录、读取项目内的 UTF-8 或带字节序标记的 UTF-16 文本，每个文件最多 8 MiB。需要写入、联网、访问项目外资料或执行原环境的测试时，由当前聊天在原授权范围内完成。
