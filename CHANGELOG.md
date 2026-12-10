# 更新记录

## 2026-12-10 · Codex Team v1.5.3 与 DSH-Codex Task v2.2.3

### 下载与升级

| 版本 | 安装包 | SHA-256 |
| --- | --- | --- |
| Codex Team v1.5.3 | [codex-team.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v1.5.3/codex-team.zip) | `2ada92206ee0abefd8d3f37fcc8a99ac9fab259c325164035c6d68d2425cbf0e` |
| DSH-Codex Task v2.2.3 | [dsh-codex-task.zip](https://raw.githubusercontent.com/xiangshangdsb-lab/coordinate-codex-sessions/main/dist/v2.2.3/dsh-codex-task.zip) | `c7bc2ce73afd433548a8504a99739c9d0362e0b8918725fb85a565df382783a2` |

解压到已安装目录之外。在解压后的技能目录运行第一版的 `python -X utf8 scripts/install_codex.py` 或第二版的 `python -X utf8 scripts/install_dsh.py`，然后开启新聊天。若 DSH 仍保留旧工具定义，空闲时退出并重新打开应用。

**旧版 V1 用户请注意**。若曾修改已安装文件并在该目录内用旧版安装器重装，原始清单可能已经改变。升级前请备份本地修改。新版本无法追溯旧安装器已记录为基线的内容。

### Codex Team

- **安装与路由**（I01、I02）。原地重装校验安装清单，遇到内容不符或缺少基线时停止。删除分工规则后保留前后标题的换行。
- **复核中断**（V01）。补问缺答的复核者之前先保存有效意见。即使补问时断流，也能继续核对同一候选的拒绝理由。缺少批准的内容不会写入项目。
- **测试收尾**（C01、C02）。同一环境中的 DSH 工作会话不再进入 V1 的收尾清单。若专用 CLI 目录暂不可用，保留封存的测试退出码并标记待处理，原目录恢复后可再执行 `finish`。

### DSH-Codex Task

- **项目验收**（D01）。原生 `edit`、`write` 开始和结束时都会使先前及执行中的检查失效。请在最后一次写入后重跑验收。回执依据可观察到的工具事件，无法覆盖其他进程或任意 Shell 命令的写入。
- **中断恢复**（D02、D03）。启动部分成功时记录已启动的工作会话。父子运行均空闲后，根据计划、原始批准、事务和文件状态补齐父回执。仅查询状态不会重新写回项目。
- **取消与总时限**（D04、D05）。派工前取消不会启动任务。已启动后取消等待可按返回的 `run_id` 查询。无界面入口将 `--goal -` 等待输入的时间纳入总预算，超时保留失败记录。
- 无界面入口用于核验真实派工，要求出现 `codex_delegate`。单文件直接修改可使用普通 DSH 聊天。安装器会在改动配置前检查两项新增共享模块。详见[使用和恢复说明](references/dsh.md)。

### 两版共用的调研和文件写回

- **调研续跑**（R01、R02）。回执迟到时核对当前归属、尝试编号及依赖。前置任务撤回或变更时，旧答复只作历史记录。符合条件的已完成答复可继续使用，避免重复派工。
- **逐项报告与汇总**（R03、R04）。区分被退回的旧稿和当前提交。汇总前保存各路线的证据及复核结果。若汇总未通过校验，使用 `auto.py --resume DIR --retry-synthesis` 可额外执行一轮汇总，含一次纠正。原任务板缺失或未完成时停止。详见[状态与恢复](references/automatic.md#状态与恢复)。
- **写入和回滚**。两版共用事务流程，各自保留原有批准校验。冷恢复发现后续文件有冲突时，先保留整批备份，避免提前清理前面文件的原件。
- **互审上下文**。主审提案始终提供全文。对较大的关联提案先提供摘要、路径与哈希，复核者可用 `review_read` 分页读取原文。批准仍绑定完整候选。证据不足时应退回。

### 验证与复现

以 [b08d61d](https://github.com/xiangshangdsb-lab/coordinate-codex-sessions/tree/b08d61d543cc59fe4c63b5ef3d8af93b14c4e36b) 为比较基线。在 Linux、Python 3.12.16、Node.js 24.22.3 上运行离线测试。

| 检查范围 | 通过 | 跳过 | 失败 |
| --- | ---: | ---: | ---: |
| 源码 Python | 233 | 1 | 0 |
| 源码 Node.js | 9 | 0 | 0 |
| 第二版 ZIP 中的 Python | 78 | 1 | 0 |
| 第二版 ZIP 中的 Node.js | 9 | 0 | 0 |
| 独立审查用例与对照 | 20 | 0 | 0 |

各组有重叠。两次跳过均为同一个 Windows 专用路径测试。两版均在含中文和空格的临时路径中验证了全新安装、从 v1.5.2 和 v2.2.2 升级、重复安装、清单校验和本地修改保护。本次未连接已登录的 Codex 或 DSH 服务，未对实际桌面会话执行清理。

- 8 位作者各提交 20,000 个 ASCII 替换字符。首轮复核提示正文合计，V1 约从 57.7 万降至 19.8 万字符，V2 约从 130.9 万降至 19.5 万字符。路径长度影响结果。统计不含按需读取、后续轮次或服务端计费。
- 2 个模拟工作会话、128 条无交叉转交的路线。构建工作上下文时，`work_context` 内的 JSON 解码从 739,712 次降至 128 次。该指标只计算这个函数的直接调用。

在仓库根目录复跑测试、安装检查与基准。压缩包逐字节校验需使用一致的源码换行和压缩环境。

```sh
python -B -m unittest discover -s tests -v
node --test tests/test_dsh_native.cjs tests/test_abort.cjs
python -B tools/build_release.py --check
python -B tools/check_upgrade.py
python -B tools/measure_reviews.py
python -B tools/measure_research.py
```
