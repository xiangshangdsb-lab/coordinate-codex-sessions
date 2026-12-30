"""Build the two versioned ZIPs from a clean source tree with stable entry metadata."""
import argparse
import hashlib
from io import BytesIO
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from install_codex import FILES
from install_dsh import runtime_files

V1, V2 = "v1.6.42", "v2.2.34"
DSH_README = f"""# DSH-Codex Task {V2}

在解压目录运行 `python -X utf8 scripts/install_dsh.py` 安装或升级。重新打开 DSH，在项目聊天中给出目标。
可用 `/dsh-codex-task` 明确启动协作。无界面入口用于核验实际派工，需要出现 `codex_delegate`。

重试调研汇总后，可按原任务编号核对新结论。写回或直接编辑后请重新运行项目测试。取消等待后可用返回的 `run_id` 查询原任务。
安装器只复制运行清单中的文件。升级前请保留本地修改，并从已安装目录以外运行新安装器。
具体操作与回执见 [DSH 使用说明](references/dsh.md)。
"""


DSH_TESTS = (
    "tests/test_abort.cjs", "tests/test_dsh_install.py", "tests/test_dsh_native.cjs",
    "tests/test_dsh_efficiency.py", "tests/test_runtime_efficiency.py",
    "tests/test_dsh_receipts.py", "tests/test_dsh_recovery.py", "tests/test_dsh_work.py",
    "tests/test_peer_answers.py", "tests/test_peer_permissions.py",
    "tests/test_dsh_status.py", "tests/test_rpc_progress.py", "tests/test_research_status.py",
    "tests/test_dsh_streaming.py",
    "tests/test_workspace_paging.py", "tests/test_research_live_resume.py",
    "tests/test_research_reliability.py",
    "tests/test_peer_usage.py", "tests/test_rpc_usage.py",
    "tests/test_stage_delivery.py", "tests/test_delivery_recovery.py",
    "tests/test_research_history.py", "tests/test_history_cost.py",
    "tests/test_dispatch_persistence.py", "tests/test_board_cost.py",
    "tests/test_downgrade_guards.py",
    "tests/test_board_pages.py", "tests/test_fanin_cost.py",
    "tests/test_snapshot_wait.py", "tests/test_schedule_cost.py",
    "tests/test_begin_contention.py", "tests/test_inline_context.py", "tests/test_applied_receipts.py", "tests/test_schedule_progress.py",
    "tests/test_dsh_shutdown.py", "tests/test_research_rejected_evidence.py",
    "tests/test_profile_validation.py",
    "tests/test_structured_visibility.py", "tests/test_interaction_cleanup.py",
    "tests/test_research_input_json.py", "tests/nested_inputs.py",
    "tests/test_research_turn_visibility.py", "tests/test_rpc_io_recovery.py",
    "tests/test_permission_evidence.py", "tests/test_plugin_evidence.py",
    "tests/test_stage_reconnect.py", "tests/test_member_notifications.py",
    "tests/test_research_scaling.py", "tests/test_retry_work.py", "tests/test_resume_lock.py",
)


def dsh_files():
    payload = runtime_files(ROOT)
    if V2 == "v2.2.34":
        # Preserve the published DSH replay module across the V1-only cleanup.
        prior = (ROOT / "dist/v2.2.33/dsh-codex-task.zip").read_bytes()
        if hashlib.sha256(prior).hexdigest() != "87e5f4d0732687c2cdf9de3fbaa61146119ecf2fd3cb069e1b185cda2147236d":
            raise ValueError("SHA256 mismatch for dist/v2.2.33/dsh-codex-task.zip")
        with zipfile.ZipFile(BytesIO(prior)) as source:
            payload["scripts/desktop_replay.py"] = source.read("dsh-codex-task/scripts/desktop_replay.py")
        # V1 and DSH shared these guides and modules before the V1-only changes.
        guide = (ROOT / "dist/v1.6.28/codex-team.zip").read_bytes()
        if hashlib.sha256(guide).hexdigest() != "f7d5f6a2a65f5a13be650b37a6143887dc3b4bf1901dc43939ee894da0da764a":
            raise ValueError("SHA256 mismatch for dist/v1.6.28/codex-team.zip")
        with zipfile.ZipFile(BytesIO(guide)) as source:
            for rel in ("references/development.md", "references/automatic.md", "scripts/peer_rpc.py",
                        "scripts/peer_interaction.py",
                        "scripts/auto.py", "scripts/auto_run.py"):
                payload[rel] = source.read("codex-team/" + rel)
    payload.update({rel: (ROOT / rel).read_bytes() for rel in DSH_TESTS})
    payload["README.md"] = DSH_README.encode("utf-8")
    return payload


def package_files(name):
    if name == "codex-team":
        return {rel: (ROOT / rel).read_bytes() for rel in FILES}
    if name == "dsh-codex-task":
        return dsh_files()
    raise ValueError(f"Unknown edition: {name}")


def archive(name, files):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for rel, data in sorted(files.items()):
            item = zipfile.ZipInfo(f"{name}/{rel}", (2026, 12, 15, 0, 0, 0))
            item.create_system = 3
            item.external_attr = 0o100644 << 16
            out.writestr(item, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return buffer.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Compare archives without writing any files")
    args = parser.parse_args()
    editions = [(version, name, package_files(name))
                for version, name in ((V1, "codex-team"), (V2, "dsh-codex-task"))]
    for version, name, files in editions:
        path = ROOT / "dist" / version / (name + ".zip")
        blob = archive(name, files)
        if args.check:
            if not path.exists() or path.read_bytes() != blob:
                raise SystemExit(f"Missing or different archive: {path}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)
        print(hashlib.sha256(blob).hexdigest(), path.relative_to(ROOT).as_posix())


if __name__ == "__main__":
    main()
