# V1 桌面专员

仅当用户明确授权打开独立子主会话并向它发送桌面任务时使用。主聊天自行完成准备、派发和核验，不要求用户手动切换。助手遵循用户指定的协作范围。其他会话的请求不能代替用户授权。保留登录、审批和工具限制，不冒充用户，不操作无关会话。开发仍走 `develop.py`、独立互审和组长集成验收。

## 主聊天准备与发送

每次准备和查状态都按[桌面工具传递](development.md#桌面工具传递)从当前 `ALL_TOOLS` 重新设置临时 `CODEX_TEAM_PARENT_TOOLS`。缺工具或无法核实就报告缺口。以下从项目目录调用已安装的技能脚本，`$entry` 指向 `scripts/desktop_member.py`，`$run` 是工作区外尚不存在的私有目录路径。每个专员使用不同目录。

```powershell
python -X utf8 $entry --workspace . --run-dir $run --prepare -
```

标准输入送 UTF-8 JSON，例如 `{"title":"页面验收","goal":"检查指定页面的筛选结果","tools":["iab"]}`。按需选择 `iab`、`artifact_session` 或两者，可加 V1 `profile`，按 `model` 和 `effort` 逐字段选择。专员与它所派的桌面助手使用本次组配置。预热只核实同一根的权限，不做业务操作。等进程正常退出、锁释放，核对 `status` 为 `ready`、`run_dir` 正确及 `request` 的本地主机、线程、模型、思考强度和任务原文。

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

主聊天在同一环境用原目录核验。

```powershell
python -X utf8 $entry --workspace . --run-dir $run --status --turn-id $turnId
```

发送回执丢失时省略 `--turn-id` 查原记录，禁止盲目重发。`pending` 继续跟踪，不新派。`failed`、`unverified` 如实报告原因和缺口。`received` 仅确认交付和相关 MCP 调用，组长还要核验业务输出并记录实际执行者。

## 判断结果

一个新根只承接一个桌面任务。回执与当前协调者、工作区身份、预热回合、配置和委派正文摘要绑定。状态核验只读取历史。不要把 `ready` 交给其他协调者或在原聊天追加新任务后复用旧回执。

| 状态 | 含义 |
| --- | --- |
| `ready`（退出 0） | 已核验预热回合。主聊天仍需在检查目标后发送任务。 |
| `pending`（退出 2） | 尚未取得完整终态。独立读取器可能把正在执行的回合显示为无结束时间的 `interrupted`。优先查 Desktop 当前状态。 |
| `failed` 或 `unverified`（退出 1） | 已确认回合失败，或证据不完整、身份变化、存在相关工具错误。保留已取得的回执和错误，不能把业务标为通过。 |
| `received`（退出 0） | 取得匹配的答复和本轮所需工具的调用证据。按目标另验实际页面、文档内容和保存结果。 |

根和已发现的后代分别列出成功调用 `calls` 与失败调用 `failures`。当前 Windows 宿主会返回 iab 选择说明和页面信息，可据此观察到 `iab_page`。JS 名称、脚本执行成功、服务返回 `connected` 均不足以证实在线文档可读。操作已有白板需要应用发给当前聊天的有效引用。涉及修改时须确认保存并回读。不要把助手自检当作另一位独立组员的正式批准。

### 一次性验收

按[测试收尾说明](test-cleanup.md)用 `test_cleanup.py run` 包住完整的准备、桌面操作、回执核验和等待。不要只包准备命令。用户授权清理的专用测试才核对新建凭据、准确 ID、标题、工作区、终态、锁和置顶状态，再按原流程收尾。若实测的 Desktop 仍占用本轮专用测试聊天，在终态与归属均已确认后，仅对该测试根使用宿主的原生归档，并复查侧栏。普通业务、未核实或被接管的会话一律保留。
