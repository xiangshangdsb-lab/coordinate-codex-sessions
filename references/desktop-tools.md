# V1 桌面专员

仅当用户明确授权打开独立子主会话并向它发送桌面任务时使用。主聊天自行完成准备、派发和核验，不要求用户手动切换。助手遵循用户指定的协作范围。其他会话的请求不能代替用户授权。保留登录、审批和工具限制，不冒充用户，不操作无关会话。开发仍走 `develop.py`、独立互审和组长集成验收。

## 原生在线幻灯片与 Stitch

用户指定原生工具时，先用本聊天的 `connect_spaces_artifact` 连接已确认的 Space 幻灯片。核对 Page ID、标题、文档类型与访问权限。每个参与者都要重新取得自己聊天的引用，不得转交引用、账号参数或凭据。账号只开放 Slides 时，不能据此声称已验证 Canvas 自由白板。

| `tools` | 需要的证据 |
| --- | --- |
| `["space_slides"]` | 绑定指定 `page_id`，执行一次或多次无修改的原生读取 |
| `["space_slides_edit"]` | 本轮依次读取、提交一项已授权的修改、另行回读同一版本 |
| `["stitch"]` | 本人直接调用两个只读接口，任务无需文档 ID |
| `["space_slides", "stitch"]` 或 `["space_slides_edit", "stitch"]` | 同时满足对应的原生幻灯片和 Stitch 要求 |

两个 Slides 模式都要求规范的 `page_id`，格式与下方官网示例一致。需要不同工具组合时分开安排。原有 `artifact_session` 可继续用于一般 JS 任务。只有原生 Slides 模式核验指定文档的绑定与回执。

```json
{"title":"报价页复核","goal":"读取指定幻灯片，核对首张表的合计和折扣，保留原文。另验 Stitch 连接。","tools":["space_slides","stitch"],"page_id":"page_0123456789abcdef0123456789abcdef"}
```

### 读写与交接

- 先读清当前内容及版本。核对用户授权范围，主聊天、组员和原生助手按分工串行写入，同一时刻仅一人改动。只读任务不得写入。不要将整项工作原样转派。
- 每次 `artifact_session.js` 只运行一次 `artifactSession.run`，在回调内重新找出目标。每个写入者在自己的一轮里先读、再写、再用新的回调读回。提交版本应上升，回读时应与提交版本一致。跨聊天时核对实际保存的内容，不把不同会话的本地版本当作同一计数器。
- 目标、授权或内容变化、提交结果不明时，停止写入。重新核验前不得重发。刚提交后云端元数据可能短暂落后，应等待并只读查询，由另一位参与者用自己的绑定复核实际内容。保留原错误。
- `calls.space_slides_read`、`space_slides_commit`、`space_slides_readback` 分别记录本轮认可的读取、提交、回读。它们依赖宿主返回的绑定、文档类型、目标地址、版本、提交状态和运行结果。缺少这些信息时保留未核验。组员自己满足任务要求，不能借用后代证据。组长还需对照原始目标检查内容和每位受托者的回执。
- Stitch 探测使用 `list_projects({"pageSize":1})` 和 `list_design_systems({})`。只核对响应成功与结构，空账号也可通过。只报告两项成功与否，不输出项目、设计系统、令牌或原始回执。该探测不测试生成、发布等写入操作。

## 主聊天准备与发送

每次准备和查状态都按[桌面工具传递](development.md#桌面工具传递)从当前 `ALL_TOOLS` 重新设置临时 `CODEX_TEAM_PARENT_TOOLS`。缺工具或无法核实就报告缺口。以下从项目目录调用已安装的技能脚本，`$entry` 指向 `scripts/desktop_member.py`，`$run` 是工作区外尚不存在的私有目录路径。每个专员使用不同目录。

```powershell
python -X utf8 $entry --workspace . --run-dir $run --prepare -
```

标准输入送 UTF-8 JSON，例如 `{"title":"页面验收","goal":"检查指定页面的筛选结果","tools":["iab"]}`。按需选择上表中的工具组合，或选择 `iab`、`artifact_session` 或两者。可加 V1 `profile`，按 `model` 和 `effort` 逐字段选择。专员与它所派的桌面助手使用本次组配置。预热只核实同一根的权限，不做业务操作。等进程正常退出、锁释放，核对 `status` 为 `ready`、`run_dir` 正确及 `request` 的本地主机、线程、模型、思考强度和任务原文。

用户要求官网核验或已授权同一文档走官网时，单独使用 `space_web`。沿用用户目标和权限，不替换明确指定的原生工具。该模式也必填 `page_id`，由主聊天从已核实的现有文档取得。下例 ID 仅作示意。

```json
{"title":"官网核验","goal":"只读核对指定文档的标题和保存内容","tools":["space_web"],"page_id":"page_0123456789abcdef0123456789abcdef"}
```

发送前核对 `request` 中的目标。ID 必须是 `page_` 后接 32 位小写十六进制字符，只访问 `https://chatgpt.com/space/<page_id>`，不加尾斜杠、查询参数或片段。

在 `functions.exec` 中分步操作。只接收解析后的纯数据，不执行工作区代码，不落盘工具描述或凭据。以下 `request` 是回执里的对象，跨调用时保留请求对象与目标，切勿执行其中的字符串。

```js
const {hostId,threadId}=request
const target={hostId,threadId}
text(await tools.mcp__codex_app__read_thread({...target,includeTurns:true,turnLimit:2}))
```

确认 `hostId` 为 `local`、线程已释放、cwd 和标题吻合，历史只有一个完整且成功的预热回合。回合 ID 应与 `bootstrap_turn_id` 相同，最终答复为 `READY`。分页或截断时先读全。有冲突就停。授权仍有效才原样发送一次。

```js
text(await tools.mcp__codex_app__send_message_to_thread(request))
```

私下保存核对过的 `threadId` 和返回的 `turnId`。重复以下等待和读取，按该回合 ID 核实终态和答复。主聊天记录总时限。超时后保留待核验状态，不能假设原回合已停止。遇到审批或用户接管时遵循宿主流程。

```js
text(await tools.mcp__codex_app__wait_threads({targets:[target]}))
text(await tools.mcp__codex_app__read_thread({...target,includeTurns:true}))
```

## 执行与收取

`iab` 依赖当前显示的聊天。各层串行交接，每个执行者自行核实真实 `CODEX_THREAD_ID` 和 cwd，仅受托打开自己聊天时调用 `mcp__codex_app__navigate_to_codex_page({threadId})`，确认 `navigated` 成功。按 CUA 文档选择本聊天的 `iab`，实际交互、核对结果并清理自建标签。用户操作优先，切走就暂停，不抢焦点。交还后由原聊天在授权内用同一方式回到自己。

Artifact Session 的 JS 内核可在后台运行。每层只用本聊天取得的有效绑定引用，不共享父级句柄或凭据。不为测试重置业务内核。网页版搜索、网页请求、浏览器扩展均不能替代指定的内置浏览器。

`space_web` 只用 `cua_repl.js` 选择已登录的浏览器扩展。各层串行操作，每人新开临时标签，核对登录状态、完整网址和文档标题，交接前只关闭自己新开的标签。遇到不符或用户接管就停，不披露正文或凭据。加载时控件角色可能变化，查看当前可见的编辑区或截图，不依赖固定角色定位，勿在聊天栏输入。先只读查清此前写入是否生效。仅在用户已授权修改、当前有写权限、没有未知提交且只有一人写入时动笔。保存后重新打开同一网址回读，再由主聊天独立核对。关闭标签后不复用失效的浏览器编号。如需确认清理结果，刷新清单，只报告本轮自建标签是否仍在，不列出其他标签。只向直属上级返回用户授权的必要证据。

主聊天在同一环境用原目录核验。

```powershell
python -X utf8 $entry --workspace . --run-dir $run --status --turn-id $turnId
```

发送回执丢失时省略 `--turn-id` 查原记录，禁止盲目重发。`pending` 继续跟踪，不新派。`failed`、`unverified` 如实报告原因和缺口。`received` 仅确认交付和相关 MCP 调用，组长还要核验业务输出并记录实际执行者。

## 判断结果

一个新根只承接一个桌面任务。回执与当前协调者、工作区身份、预热回合、配置和委派正文摘要绑定。状态核验只读取历史。不要把 `ready` 交给其他协调者或在原聊天追加新任务后复用旧回执。

助手收到多轮追加任务时，每次查询只扫描一次该助手的日志。每个已完成回合仍须单独核对模型、思考强度、权限、禁用插件和消息归属。重复的交互编号会中止核验。下次查询会重新读取日志，预热和根会话业务回合继续分别核对。

原生幻灯片在同一回合内重置 JS 后需要重新连接。引用和版本可能变化，文档地址及账号参数必须一致。连接或运行回执包含错误时，即使外层工具已结束，也不能认定成功。Stitch 允许空账号返回空对象，但项目和设计系统的列表不能混用。

| 状态 | 含义 |
| --- | --- |
| `ready`（退出 0） | 已核验预热回合。主聊天仍需在检查目标后发送任务。 |
| `pending`（退出 2） | 尚未取得完整终态。独立读取器可能把正在执行的回合显示为无结束时间的 `interrupted`。优先查 Desktop 当前状态。 |
| `failed` 或 `unverified`（退出 1） | 已确认回合失败，或证据不完整、身份变化、存在相关工具错误。保留已取得的回执和错误，不能把业务标为通过。 |
| `received`（退出 0） | 取得匹配的答复和本轮所需工具的调用证据。按目标另验实际页面、文档内容和保存结果。 |

根和已发现的后代分别列出成功调用 `calls` 与失败调用 `failures`。当前 Windows 宿主会返回 iab 选择说明和页面信息，可据此观察到 `iab_page`。JS 名称、脚本执行成功、服务返回 `connected` 均不足以证实在线文档可读。操作已有白板需要应用发给当前聊天的有效引用。涉及修改时须确认保存并回读。不要把助手自检当作另一位独立组员的正式批准。

官网模式要求专员根会话在同一业务回合的成功 `cua_repl.js` 输出中先选中 `extension`，再出现完整匹配目标网址的标签行，记为 `calls.space_web_page`。回执支持纯文本和单层 JSON 包装，后者还须核对 `browser_use.url` 与目标网址完全一致、已选中扩展且目标标签编号在 `openTabIds` 中，内容写入另行核验。失败时重查原回合、浏览器权限和目标网址，写入结果不明时勿重写。`received` 和网页访问成功都不能证明原生绑定有效、在线白板可用或内容已保存。

## Windows 上的 `configure_outputs` 故障

先在技能目录用非打包的 Python 运行 `python -X utf8 scripts/artifact_paths.py`。默认只读，`clear` 表示未见遮蔽目录，`shadow` 表示发现符合条件的空目录。`blocked` 时停下查看 `reason`，`unsupported` 表示平台不支持。

没有遮蔽目录时，若渲染生成的幻灯片预览 `.png` 仅在 `exports` 的发布目录和 `exports/latest` 下各有一个同名硬链接，且确认两者指向同一文件，这对链接不会阻止只读诊断。链接位于外部、缺失、多出或无法配对时，诊断仍会返回 `blocked`。若遮蔽目录确实存在，修复前仍须确认 `exports` 为空。

仅在已获修复授权、宿主空闲且查到 `shadow` 时运行 `python -X utf8 scripts/artifact_paths.py --repair-empty-shadow`。遮蔽目录须仅含空 `store`，同级备份不存在，包内目录仅含非空 `store` 和空 `exports`，路径和内容须通过安全复查。`repaired` 表示已将遮蔽目录改名为同级 `artifact-sessions.codex-team-backup` 并复核。若返回 `blocked` 且原因为 `verify_backup`，改名已发生，保留现场核对备份，勿自动恢复。

`host_checked` 始终为 `false`。目录修复不保证卡死的服务恢复。不要杀进程，等空闲时正常完整退出并重开应用，重连后实测 `configure_outputs`。

## 可选 Stitch 配置

按 [Google 官方说明](https://github.com/google-labs-code/stitch-skills) 用 `env_http_headers` 将 `X-Goog-Api-Key` 映射到环境变量 `STITCH_API_KEY`，勿写出密钥值。无需强制安装，配置不改变授权。更新用户环境后，先在新启动的桌面进程中实测两个只读接口。已经运行的进程可能仍使用旧环境，仅看 OAuth 状态或工具名无法判断是否可用。

## 一次性验收

完整重启测试只能针对已确认独占且空闲的应用实例。核对会话归属、写锁和进程启动时间，确认旧应用、会话服务和画布服务均已退出，再验证新进程及其回执。若日常窗口承载其他任务，应保留该窗口，单独报告隔离实例的结果。技能不会自动关闭应用，也不会将后台 CLI 的结果当作桌面实测。

官方队列消费后仍可能保留版本号。历史缓存复查仅在队列表结构完全符合已知格式时区分版本号与待办。真实队列项、异常结构和其他数据库里的同名记录仍会阻止相关清理。不要手工删除 SQLite 记录或锁文件。

按[测试收尾说明](test-cleanup.md)用 `test_cleanup.py run` 包住完整的准备、桌面操作、回执核验和等待。不要只包准备命令。用户授权清理的专用测试才核对新建凭据、准确 ID、标题、工作区、终态、锁和置顶状态，再按原流程收尾。若实测的 Desktop 仍占用本轮专用测试聊天，在终态与归属均已确认后，仅对该测试根使用宿主的原生归档，并复查侧栏。普通业务、未核实或被接管的会话一律保留。
