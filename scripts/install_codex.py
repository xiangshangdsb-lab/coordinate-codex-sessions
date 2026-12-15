# -*- coding: utf-8 -*-
"""Install the standalone Codex edition and route ordinary development goals to it."""

import argparse
import codecs
import hashlib
import json
import os
from pathlib import Path
import re

from install_files import commit, ensure_ready, preflight
from peer_files import bind_workspace

NAME = "coordinate-codex-sessions"
SOURCE = Path(__file__).resolve().parents[1]
FILES = (
    "SKILL.md", "agents/openai.yaml", "references/automatic.md",
    "references/development.md", "references/test-cleanup.md", "references/workflow.md",
    "scripts/auto.py", "scripts/auto_run.py", "scripts/board.py", "scripts/develop.py",
    "scripts/develop_checkpoint.py", "scripts/native_agents.py",
    "scripts/desktop_recents.ps1", "scripts/develop_files.py", "scripts/file_transaction.py", "scripts/install_codex.py",
    "scripts/install_files.py", "scripts/notify.py", "scripts/review_context.py",
    "scripts/peer_files.py", "scripts/peer_interaction.py", "scripts/peer_permissions.py", "scripts/peer_rpc.py", "scripts/test_cleanup.py",
    "scripts/test_session_store.py", "scripts/worker_models.py",
)

# v1.1.0 was distributed as a ZIP without an install manifest.
LEGACY = {
    "SKILL.md": "fb09e3bb706843f2ee0fc212a6758d658e4b0c514fdb8d69a8ecb0eb152f6db5",
    "agents/openai.yaml": "3223c37a5230cd4e4381e0abfb76aabc92a6577185b6445c599aed21e50199bb",
    "references/automatic.md": "59f67a569bbc0d72e6e28c7f538231a947ab6074616467928d2fa0f0794b3cbb",
    "references/workflow.md": "fdbc2777746ccdd9841fdf54ae4d61d30eb44d78bf97a198d528a6995dd830af",
    "scripts/auto.py": "807a327a587daf861eae132442f64b4cc574a736933479317e073e6e56554c61",
    "scripts/auto_run.py": "345b3feceb2d6ec75859e2ecc54914c1e8008672727108050872683bedf872c2",
    "scripts/board.py": "d640568f929b830cb6290140d9d7b657a723730cd223cb951bb32a064f87ce74",
    "scripts/notify.py": "3041505e316342d252501ee11c5783ef52eb2e5f5f3c6b126fd01777b54a78a4",
    "scripts/peer_files.py": "fb0115853495949b62096795d3e105e9724439d3dceca79e0d1f405f8bbfae76",
    "scripts/peer_rpc.py": "72cbc48f33a5df1cfa5bfcb137557d002e4cc57c4047790a0f15524936fa8731",
    "scripts/worker_models.py": "4b30d681b30782fe10fb817ca2cd92a154130b7c839347dbbaf16ba2f8d629a3",
}
BEGIN = "<!-- BEGIN coordinate-codex-sessions V1 -->"
END = "<!-- END coordinate-codex-sessions V1 -->"
ROUTING = """## Codex Team 项目开发分工

用户在 Codex 主聊天用「子主会话」发起工作时，显式调用第一版 `$codex-team`。读取该技能，按目标运行开发分工或只读调查，即使任务较小也遵循用户的协作选择。只有关键词时沿用对话中已明确的目标；目标缺失时只询问目标。仅引用、解释、设置这个词或明确要求停用时，按用户的原意处理。

在直接接收用户开发目标的 Codex 主聊天里，先检查项目的验收条件、源码职责和测试入口。若工作包含可分别验收的实现职责，应由主聊天先读取已安装的 `$codex-team`，按真实文件和依赖拆分任务，并在首次源码修改前运行该技能的 `scripts/develop.py --workspace . --plan -`。用 UTF-8 输入含 `goal`、`tasks` 的计划，每个 task 的 title 填简明职责名称，由 2–8 个独立 Codex 根会话分别提交具体改动和复核其他会话的成果。只给业务目标即可启动，主聊天自行决定如何拆分及需要几位作者。

子任务能并行交付独立结果或对关键结论提供独立核验时，组长和组员可在用户授权及宿主支持的范围内使用工具、调用原生助手并递归委派。只传本项所需的规则、证据和验收条件。每位组员在各自草稿目录开展编辑和试验，用 read_files 登记关键只读依赖，经另一独立根会话复核后由组长协调共享项目写入。缺资料向直接委派者索取。父级负责核对决定性证据、裁定冲突、整合结果并收尾。单项小改、纯问答或受宿主限制且能自行完成的工作可直接处理。用户指定单人或范围时，按其要求执行。

按技能所述，在启动每位作者、复核人或各层原生助手前，逐项选择配置。同批按各自职责配置。新建 V1 运行的根组员和各层原生助手在所有难度下均默认 gpt-6.3-astra / ultra。模型和思考强度逐字段采用用户指定的个人设置，未指定的字段再按用户限定的范围采用组设置。个人设置仅在用户明确指定时才适用于下级助手。使用当前宿主支持的设置，报告不可用项，实际配置不可见时标为未知。替换配置须经用户授权。

独立会话的开发与互审经上述 V1 入口执行。每份候选由另一名独立组员复核，可依据静态检查批准。主聊天核对同一运行回执中的作者、复核人、改动及批准，在原项目运行测试并检查退出码。已有运行先查状态，沿用仍有效的证据，确认需要时再续跑或交接。运行中查看请求，宿主需要用户输入或批准时由主聊天转达并传回实际答复。"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def managed(data, include, previous_hash):
    """Return a new UTF-8 document while retaining all non-managed bytes."""
    if data is None and not include:
        return None
    data = data or b""
    bom = codecs.BOM_UTF8 if data.startswith(codecs.BOM_UTF8) else b""
    text = data[len(bom):].decode("utf-8")
    content = BEGIN + "\n" + ROUTING + "\n" + END
    if BEGIN in text or END in text:
        match = re.search(r"(?ms)^" + re.escape(BEGIN) + r"\r?\n.*?^" + re.escape(END) + r"(?=\r?$)", text)
        if not match or text.count(BEGIN) != 1 or text.count(END) != 1:
            raise ValueError("Incomplete or duplicated coordinate-codex-sessions markers in the global guidance.")
        block = match.group().replace("\r\n", "\n")
        if block != content and digest(block.encode()) != previous_hash:
            raise ValueError("The installed routing block contains local edits; preserve those edits before updating.")
        start, end = match.span()
        # Text added after installation may use a different newline convention.
        newline = "\r\n" if match.group().startswith(BEGIN + "\r\n") else "\n"
        if include:
            new = content.replace("\n", newline)
            return bom + (text[:start] + new + text[end:]).encode()
        # The installer adds both separators and the line ending when it appends a block.
        if start >= 2 * len(newline) and text[:start].endswith(newline * 2):
            start -= 2 * len(newline)
        if text[end:].startswith(newline):
            end += len(newline)
        left, right = text[:start], text[end:]
        if left and right and not left.endswith(("\r", "\n")) and not right.startswith(("\r", "\n")):
            left += newline
        return bom + (left + right).encode()
    if not include:
        return data
    newline = "\r\n" if "\r\n" in text else "\n"
    return bom + (text + (newline * 2 if text else "") + content.replace("\n", newline) + newline).encode()


def install(home, source=SOURCE, remove_routing=False):
    home = home.expanduser().resolve()
    pending = home / ".coordinate-v1-install-pending"
    ensure_ready(pending)
    home.mkdir(parents=True, exist_ok=True)
    workspace = bind_workspace(home)
    target = home / "skills" / NAME
    manifest = target / ".codex-v1-install.json"
    original_manifest = preflight(workspace, manifest)
    record = json.loads(original_manifest.data) if original_manifest else {}
    if not isinstance(record, dict) or not isinstance(record.get("files", {}), dict):
        raise ValueError(f"Invalid install manifest: {manifest}")
    previous = record.get("files", {})
    changes = []
    hashes = {}
    if not remove_routing:
        source = Path(source)
        in_place = target.is_dir() and source.samefile(target)
        if in_place:
            # A self-install can restore routing, but the installed copy cannot
            # certify local edits as a new release for the next upgrade.
            hashes = dict(previous)
        for rel in FILES:
            dest = target / rel
            old = preflight(workspace, dest)
            if in_place:
                if old is None or rel not in previous:
                    raise ValueError(f"Missing file or release baseline for {dest}. "
                                     "Run the installer from a separate release or source checkout.")
                if digest(old.data) != previous[rel]:
                    raise ValueError(f"Local edits in {dest}; preserve them before reinstalling.")
                continue
            new = (source / rel).read_bytes()
            hashes[rel] = digest(new)
            if old is None or old.data != new:
                if old is not None and digest(old.data) not in (previous.get(rel), LEGACY.get(rel)):
                    raise ValueError(f"Local edits in {dest}; preserve them before upgrading.")
                changes.append((dest, old, new))
    override = home / "AGENTS.override.md"
    primary = home / "AGENTS.md"
    documents = {p: preflight(workspace, p) for p in (override, primary)}
    override_doc = documents[override]
    # A user can clear the override while leaving our generated block in
    # place. That block alone must not keep masking the primary guidance.
    preferences = managed(override_doc.data, False, record.get("routing")) if override_doc else None
    active = override if preferences and preferences.decode("utf-8-sig").strip() else primary
    # Respect a newly added override on reinstall; leave only one active routing block.
    for entry, old in documents.items():
        old_data = old.data if old else None
        new = managed(old_data, not remove_routing and entry == active, record.get("routing"))
        if old_data != new:
            changes.append((entry, old, new))
    if not remove_routing:
        routing_hash = digest((BEGIN + "\n" + ROUTING + "\n" + END).encode())
        updated = json.dumps({"files": hashes, "routing": routing_hash}, indent=2).encode() + b"\n"
        if original_manifest is None or updated != original_manifest.data:
            changes.append((manifest, original_manifest, updated))
    commit(workspace, pending, changes)
    return {"skill": str(target), "guidance": str(active), "routing": "removed" if remove_routing else "installed"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"))
    parser.add_argument("--remove-routing", action="store_true", help="Remove the global guidance and retain the installed skill")
    args = parser.parse_args()
    try:
        print(json.dumps(install(args.codex_home, remove_routing=args.remove_routing), ensure_ascii=False))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
