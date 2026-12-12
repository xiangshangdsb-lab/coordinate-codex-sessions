# 命令和通信方式

脚本使用 Python 3.8+ 和 SQLite 标准库。选择一个所有参与会话都能用同一路径访问的本机磁盘目录，每个协作任务使用一个独立的数据库。参与者共享该数据库的写权限，短名和 UUID 用于协作归属与消息路由。跨机器工作需要另外部署同步状态服务。

以下 PowerShell 示例把技能目录从 `CODEX_HOME` 或用户的 `.codex` 中定位。若使用项目内安装，把 `$skill` 设为实际技能目录。

```powershell
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skill = Join-Path $codexRoot 'skills/coordinate-codex-sessions'
$board = Join-Path $skill 'scripts/board.py'
$notify = Join-Path $skill 'scripts/notify.py'
$db = Join-Path (Get-Location).Path 'session-collaboration.sqlite3'
```

## 先查已有进度

指定已有会话、任务板或运行目录时，组长先核对归属、状态和回执。用 `python $board --db $db status` 查看共享任务板，用相应入口的 `--status` 查看自动运行。任务仍在进行时继续跟进原任务。复用经核验且仍然有效的结果，确需恢复时按原入口接续。调研可恢复指定运行，开发的 `--resume` 用于已有的复核后文件事务。交接时传确认过的原会话 ID、职责、依据和待办，遵守用户指定的会话范围。

## 初始化和认领

新建协作板时，在 A 中初始化，再让 B 使用同一个数据库绝对路径并独立登记。以会话工具返回的 UUID，或该会话自身的 `CODEX_THREAD_ID` 为准。

```powershell
python $board --db $db init --goal '比较十条路线并交付结论' --acceptance '十条路线均有证据和他人验收，汇总注明推荐与排除依据' --lead a
python $board --db $db join --actor a --thread $env:CODEX_THREAD_ID
# 以下登记在 B 自己的会话执行。B 使用 A 传来的数据库绝对路径。
python $board --db $db join --actor b --thread $env:CODEX_THREAD_ID
```

```powershell
python $board --db $db add --actor a --id r01 --question '现有数据能否验证基准？' --deliverable '证据与结论' --acceptance '给出复查方法'
python $board --db $db add --actor a --id r02 --question '新方法是否满足同一基准？' --deliverable '比较结果' --acceptance '引用基准证据' --depends r01
python $board --db $db claim --actor a
python $board --db $db status
```

`--depends` 和 `--resource` 可重复。资源名是团队约定的锁名，涉及同一份内容的路线使用同一个锁名。仅在确有专长或资源分工时设置 `--assignee`。通常用不指定任务的 `claim`，也可以用 `--task r01` 选择一条可执行路线。返回任务为空时，查看待验收项、前置依赖、租约和阻塞。

```powershell
python $board --db $db checkpoint --actor a --task r01 --token $token --note '基准数据已读取，下一步校验边界'
python $board --db $db submit --actor a --task r01 --token $token --result '基准可验证' --evidence '证据路径及复查命令'
python $board --db $db review --actor b --task r01 --attempt 1 --verdict accept --note '独立复查命令、预期和实测结果'
```

从复核当时的任务状态取得 `--attempt`。 `review --verdict revise` 退回并保留审查理由。持有任务的会话可用 `block --actor a --task r01 --token $token --note '恢复条件'` 暂停该任务，Lead 用 `unblock --actor a --task r01 --note '条件已满足'` 解锁。 `stop --actor a` 和 `resume --actor a` 用于整板暂停与恢复。整体交付完成后，Lead 运行 `finish --actor a --summary '整合结论' --evidence '最终成果及复查位置'`。

## 讨论和回执

```powershell
python $board --db $db tell --actor a --to b --kind proposal --task r01 --body '用现有证据作为统一基准，请检查边界。'
python $board --db $db inbox --actor b --unread
python $board --db $db ack --actor b --message 1
python $board --db $db tell --actor b --to a --kind evidence --task r01 --reply-to 1 --body '边界样本改变了结论，证据见任务附件。'
```

从 `tell` 的输出读取消息 ID。收到消息后以任务、产生证据的会话和现有授权为上下文判断。ACK 表示已读，采纳、异议或后续操作用单独消息说明。

### 同一 App Server 上唤醒会话

```powershell
python $notify --db $db send --actor a --message 1 --remote 'ws://127.0.0.1:端口' --wait 20
python $notify --db $db receipt --actor a --message 1
```

替换示例端口为接管目标会话的真实地址。本机默认守护进程已可达时可以省略 `--remote`。服务需认证时传 `--remote-auth-token-env` 和已存在的环境变量名。

发送前，任务板在同一次事务中核对收件会话、已读状态和任务板状态，并登记发送尝试。确认已读或任务板暂停后，不会再登记新的唤醒尝试。已登记并交给 CLI 的通知仍可能送达。排队时的恢复警告也会保留。只有 `ack_at` 有值表示对方已读。等待逾时先读 `receipt` 并核对 UUID 和服务归属。对方仍可主动读取数据库。确认需要重新唤醒时才使用 `send --retry`。

### 普通桌面会话主动收件

双方各在自己的聊天里启动该技能并传入共同的数据库路径。在已处于工作回合的普通桌面会话中，用以下操作短时等待消息。

```powershell
python $notify --db $db wait --actor b --seconds 20
```

每次返回后读取板上状态、处理消息或任务，并按需再次等待。已结束回合的桌面会话可以在下一次进入工作回合后处理此前累计的收件。
