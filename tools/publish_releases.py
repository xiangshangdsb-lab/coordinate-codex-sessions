"""Check the declared ZIPs offline, or publish them with gh and verify their bytes."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from build_release import V1, V2

ROOT = Path(__file__).resolve().parents[1]
REPO = "xiangshangdsb-lab/coordinate-codex-sessions"
# Validate both archives, but publish only the selected tags. The last is latest.
PUBLISH_TAGS = (V1,)
RELEASES = [
    (V1, "首轮工具和组员已读",
     "独立开发组逐会话核对实时连接和工具名。九位作者均在首轮调用 Comfy Cloud，完成九份独立复核。"
     "另测九位桌面专员，每人只用一个回合调用画布 JS 和 Comfy Cloud。"
     "后台根缺三个桌面画布工具，桌面专员未暴露额外权限请求工具，实际权限均为完全访问。"
     "桌面交付后按会话和回合核验，九个未读标记同步后为零。"
     "本轮同条件九人实测，进程树私有提交采样峰值从 4,702.9 MiB 降至 3,001.6 MiB。用时从 134.97 秒增至 176.52 秒。新版仍比上次未逐人调用服务的历史记录高 199.1 MiB。"
     "仅发布 Codex Team。DSH-Codex Task v2.2.34 保持不变。"),
    (V2, "DSH 桌面单目标派工与首轮工具就绪",
     "首轮等待宿主明确报告正在启动的 MCP，保留现有模型、审批和独立复核。"
     "派工前检查项目指令文件，避免把 AGENTS.md 或 CLAUDE.md 当作变更或复核输入。"
     "安装后在 DSH 桌面只发一条业务目标，首次派工即选出三位独立作者，三项交叉批准通过，7 项单测通过并返回最终答复。"
     "桌面聊天和无界面入口的验收记录分开列出。"),
]


def check(ok, hint):
    if not ok:
        raise ValueError(hint)


def packages():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    for tag, subtitle, summary in RELEASES:
        v1 = tag.startswith("v1.")
        name = "codex-team" if v1 else "dsh-codex-task"
        title = ("Codex Team" if v1 else "DSH-Codex Task") + f" {tag} · {subtitle}"
        installer = "install_codex.py" if v1 else "install_dsh.py"
        path = ROOT / "dist" / tag / (name + ".zip")
        digest = sha256(path.read_bytes()).hexdigest()
        check(any(path.relative_to(ROOT).as_posix() in line and digest in line
                  for line in changelog.splitlines()), f"{tag} archive checksum does not match CHANGELOG.md")
        with ZipFile(path) as archive:
            check(archive.testzip() is None and f"{name}/scripts/{installer}" in archive.namelist(),
                  f"{tag} archive missing installer or failed CRC check")
        base = f"https://github.com/{REPO}"
        other = ("DSH-Codex Task", V2) if v1 else ("Codex Team", V1)
        restart = "新开 Codex 聊天" if v1 else "空闲时重新打开 DSH，进入新的项目聊天"
        section = "首轮工具和组员已读" if v1 else "多层工具与桌面验收"
        report = "first-turn-tools.md" if v1 else "verification.md#本版验收"
        notes = (f"[下载 {path.name}]({base}/releases/download/{tag}/{path.name}) · "
                 f"[另一版 {other[0]} {other[1]}]({base}/releases/tag/{other[1]})\n\n"
                 f"{summary}\n\n"
                 "未核清的启动回执请用本版恢复，核实后再回退。单独安装不会处理旧任务板。分页需要 Python 3.11 或更新版本。流式遍历中途失效时请丢弃已读部分。"
                 f"[用法与回退]({base}/blob/{tag}/references/workflow.md#大任务板的分页读取) · "
                 f"[组员提醒与恢复原设置]({base}/blob/{tag}/references/development.md#组员完成提醒) · "
                 f"[实测与限制]({base}/blob/{tag}/references/{report})\n\n"
                 "## 安装与升级\n\n升级前备份本地修改。把 ZIP 解压到已安装目录以外，"
                 f"在解压出的 `{name}` 目录中运行以下命令，完成后{restart}。\n\n"
                 f"```sh\npython -X utf8 scripts/{installer}\n```\n\n"
                 f"SHA-256 `{digest}`\n\n[使用说明]({base}/blob/{tag}/README.md) · "
                 f"[更新记录与验收范围]({base}/blob/{tag}/CHANGELOG.md#{section})\n")
        yield tag, path, title, notes, digest


def cli(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True, encoding="utf-8").strip()


def publish(package, target, releases):
    tag, path, title, notes, digest = package
    with TemporaryDirectory() as tmp:
        if tag not in releases:
            notes_file = Path(tmp) / "notes.md"
            notes_file.write_text(notes, encoding="utf-8")
            cli("gh", "release", "create", tag, str(path), "--repo", REPO, "--target", target,
                "--title", title, "--notes-file", str(notes_file),
                "--latest" if tag == PUBLISH_TAGS[-1] else "--latest=false")
        details = json.loads(cli("gh", "release", "view", tag, "--repo", REPO,
                                 "--json", "isDraft,isPrerelease,assets,url"))
        check(not details["isDraft"] and not details["isPrerelease"], f"{tag} is not a public final release")
        check(any(a["name"] == path.name for a in details["assets"]), f"{tag} missing expected asset")
        check(cli("gh", "api", f"repos/{REPO}/commits/{tag}", "--jq", ".sha") == target,
              f"{tag} does not resolve to expected commit")
        cli("gh", "release", "download", tag, "--repo", REPO, "--pattern", path.name, "--dir", tmp)
        check(sha256((Path(tmp) / path.name).read_bytes()).hexdigest() == digest,
              f"{tag} asset differs from the checked archive")
        print("Verified release", details["url"], digest, flush=True)


def publish_all(items):
    head = cli("git", "rev-parse", "HEAD")
    tags = set(cli("gh", "api", f"repos/{REPO}/tags", "--paginate", "--jq", ".[].name").splitlines())
    releases = set(cli("gh", "api", f"repos/{REPO}/releases", "--paginate", "--jq", ".[].tag_name").splitlines())
    # Resolve conflicts for both editions before creating either release.
    for tag, *_ in items:
        if tag in tags or tag in releases:
            actual = cli("gh", "api", f"repos/{REPO}/commits/{tag}", "--jq", ".sha")
            check(actual == head, f"{tag} already points to another commit")
    for tag, path, *_ in items:
        original = subprocess.check_output(["git", "show", f"{head}:{path.relative_to(ROOT).as_posix()}"], cwd=ROOT)
        check(original == path.read_bytes(), f"{tag} package differs from its target commit")
    # Verify any existing assets first, including when retrying a partial publish.
    for item in sorted(items, key=lambda item: item[0] not in releases):
        publish(item, head, releases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="Publish missing GitHub releases after validation")
    args = parser.parse_args()
    items = list(packages())
    for tag, path, _, _, digest in items:
        print(tag, path.name, digest, flush=True)
    if args.publish:
        publish_all([item for item in items if item[0] in PUBLISH_TAGS])


if __name__ == "__main__":
    main()
