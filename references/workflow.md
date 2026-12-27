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

### 大任务板的分页读取

两个版本的 board.py 共用此入口。分页需要 Python 3.11 或更高版本。旧版完整读取方式仍然可用。查看最新事件、指定任务的未读消息或按页检查全部公开状态时可运行以下命令。

```powershell
python $board --db $db page events --reverse --limit 64
python $board --db $db page inbox --actor b --task r01 --unread --stream
python $board --db $db page tasks --limit 32 --stream
python $board --db $db page snapshot --stream
```

不加 `--stream` 只读取一个窗口。每次调用重新观察当前数据库，不能拼接多次调用的结果。默认按主键升序，`--reverse` 在各段内倒序。事件和消息按整数 ID，任务按任务 ID 字典序，参与者按短名。snapshot 依次输出项目、参与者、任务、事件，单页模式只包含第一段。读取不会确认消息。收件箱要求指定已登记的收件人，与原入口一样，短名用于路由，操作系统仍负责文件访问权限。

流式输出每行是一个 JSON 对象。每页最多 1–256 条中指定的数量（默认 64），items 的 ASCII JSON 最多 1 MiB。按任务和未读状态筛选时，每页最多推进 512 个候选键，可能遇到空页。收件箱截止键仅针对该收件人，筛选条件不会改变截止键。不要用空页或条数判断结束。

- 检查 sequence 从 1 连续递增，各段的 cutoff 保持不变，after 与同一段上一页的 through 相等。through 是已扫描到的键，可能不在 items 中。
- 只在退出码为 0 且收到最后一页 `more=false` 后接受整份结果。中途不确认消息、不发任务、不应用部分结果。Python 可使用 `board.read_page(path, "events", reverse=True)`，或在 `with contextlib.closing(board.read_pages(path, "snapshot")) as pages:` 中逐页处理。需要传递 JSON 行时使用相同参数的 `board.read_page_lines`，返回不含换行符的 ASCII 字符串。不要再次调用 `json.dumps` 编码整行。
- `page_invalidated` 表示遍历期间数据库有变化。即使只是追加或无关提交也可能失效。异常、缺页、截断或重启均须丢弃整个前缀。可在写入间隙重新从头读取一次。持续写入时只查看独立窗口，或在能接受更高内存和读锁成本时显式使用 `status` 或 `inbox --actor b` 做一次完整读取，再在结果中应用相同筛选。
- `page_too_large` 表示单条记录无法安全装入分页预算，`page_unsupported` 表示运行时不支持限制。此时可使用完整入口。遇到 `page_corrupt` 或 `page_database` 要先核对数据库及原文，不能绕过损坏检查或自动重发。请勿在数据库打开期间用文件复制覆盖它。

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

### 调研任务板回退前的送达检查

从 v1.6.21 / v2.2.31 起，新版对受送达协议保护的任务板成功提交初始化后，三条 SQLite 触发器会保留在该板。仅安装软件不会改动已有任务板。回退前先停掉执行者，在新版中用原目录及同一份方案核清所有未决回执。对于上一版记录的待核实指针，新版也会接管。无需也不要手改指纹、删除触发器、清除回执或复制一份任务重发。

旧进程在写入发送意图时仍须通过项目状态、任务、身份和租约检查。未决启动回执可能令旧版提示 `That state directory belongs to a different plan` 或拒绝写入。请回到新版核对实际方案、对应线程、回合和保留的原文。证据缺失、损坏或冲突时停止并保留现场。拒绝授权、中断或失败的结果不能靠一条迟到的成功历史改判。上一版只有空正文的未绑定回执无法区分单纯等待和同时发生的失败，遇到后来声称成功的历史也会暂停，需人工核实。只有核清后才可回退，回退版本仍只有自身的恢复能力。

这项保护依赖同一数据库和先落库再发送的协议。未成功完成新版初始化、绕过数据库的实现、原文和校验信息同时遭改写、已提交发送意图后的外部副作用均不在保证范围内。校验值不能证明来源。不能承诺宿主严格只执行一次。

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
