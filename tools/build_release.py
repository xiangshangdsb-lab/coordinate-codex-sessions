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
from install_dsh import V1_ONLY

V1, V2 = "v1.5.4", "v2.2.4"
DSH_README = f"""# DSH-Codex Task {V2}

在解压目录运行 `python -X utf8 scripts/install_dsh.py` 安装或升级。重新打开 DSH，在项目聊天中给出目标。
可用 `/dsh-codex-task` 明确启动协作。无界面入口用于核验实际派工，需要出现 `codex_delegate`。

重试调研汇总后，可按原任务编号核对新结论。写回或直接编辑后请重新运行项目测试。取消等待后可用返回的 `run_id` 查询原任务。
具体操作与回执见 [DSH 使用说明](references/dsh.md)。
"""


def dsh_files():
    paths = set()
    for pattern in ("scripts/*.py", "references/*.md", "references/*.yml", "integrations/dsh/*.cjs",
                    "tests/test_dsh_*.py", "tests/test_dsh_native.cjs", "tests/test_abort.cjs",
                    "tests/test_peer_answers.py", "tests/test_peer_permissions.py"):
        paths.update(p.relative_to(ROOT).as_posix() for p in ROOT.glob(pattern))
    paths.difference_update(V1_ONLY)
    payload = {rel: (ROOT / rel).read_bytes() for rel in paths}
    payload["SKILL.md"] = payload["references/dsh-skill.md"]
    payload["README.md"] = DSH_README.encode("utf-8")
    return payload


def archive(name, files):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for rel, data in sorted(files.items()):
            item = zipfile.ZipInfo(f"{name}/{rel}", (2026, 12, 10, 0, 0, 0))
            item.create_system = 3
            item.external_attr = 0o100644 << 16
            out.writestr(item, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return buffer.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Compare archives without writing any files")
    args = parser.parse_args()
    editions = [(V1, "codex-team", {p: (ROOT / p).read_bytes() for p in FILES}),
                (V2, "dsh-codex-task", dsh_files())]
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
