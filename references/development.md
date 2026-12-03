# 从业务目标交付代码

主聊天决定怎样拆分需求，并将计划交给 `scripts/develop.py`。每个写入目标只分给一个负责人。把业务接口和验收条件交代清楚，让其他会话能够检查最终将要写入的改动。下面是一份示例计划，路径需替换为实际项目文件。

```json
{
  "goal": "让日结工具按门店的现行规则生成收款交接单",
  "tasks": [
    {
      "id": "ledger",
      "title": "收款核算",
      "goal": "根据账本计算实收和退款。返回以分为单位的整数结果，使交接单能够核平。",
      "files": ["ledger.py"]
    },
    {
      "id": "report",
      "title": "交接报表",
      "goal": "按交接规范输出账本结果，并为零交易日提供完整报表。沿用公开 CLI。",
      "files": ["report.py", "test_report.py"]
    }
  ]
}
```

组员可以把一个具体问题交给一层只读原生子智能体，例如按给定规则独立算出边界值。给助手附上必要的规则或源码片段，并核对它返回的依据。项目专用的 `workspace_read` 和 `workspace_list` 由独立组员调用。组员对提交和复核意见负责，组长在原工作区跑验收。可以用回执的 `workers[].thread_id` 生成桌面聊天链接。

当开发任务涉及多个互不依赖的模块时，将它们分给各自的实现者。若几份文件必须由同一人修改，可以增加一位独立核对契约和边界条件的工作者，配置 `"role": "check", "files": []` 并写明具体核查任务。每位工作者随后还会审查另一份提案。

在 PowerShell 中，将计划写到项目外的临时文件后可以这样启动：

```powershell
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$entry = Join-Path $codexRoot 'skills/coordinate-codex-sessions/scripts/develop.py'
python -X utf8 $entry --workspace . --plan $planPath
```

也可传 `--plan -` 并从标准输入发送 UTF-8 JSON。主聊天负责运行与跟进这条命令，保留启动时输出的私有运行目录。若宿主支持等待异步命令，等待原命令，避免再次提交同一计划。

每次运行保存作者及复核会话 ID、原始提案、复核意见、写入文件哈希和结果。执行器确认基线一致、全部提案获准后写回。发生中断时，先用 `--workspace <项目> --run-dir <运行目录> --status` 查询状态，已完成互审的文件事务可以用 `--resume` 接续。请将包含源码改动的记录放在本机私有目录。

默认模型和思考强度为 `gpt-6.2-sol / ultra`。可用计划顶层 `profile` 指定本批的设置，每项任务也可提供自己的 `profile`。例如 `{"difficulty":"routine"}` 选择 `gpt-6.2-sol / medium`，`{"difficulty":"complex"}` 选择 `gpt-6.2-astra / ultra`，`{"model":"gpt-6.2-astra","effort":"high"}` 采用用户指定值。以本机 Codex 的可用模型和回执中的实际配置为准。

当前写入支持普通 UTF-8 文本文件，单文件上限 2 MiB，工作区所在文件系统需支持硬链接。`applied` 表示经复核的改动已经写入；主聊天随后在原项目中执行验收测试。
