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
# Only the current pair may be created. Historical releases stay untouched.
RELEASES = [
    (V1, "避免恢复重派与失效审批待办",
     "规划和汇总已观察到任务运行时，短暂查不到历史会继续等待原结果，仍受总截止时间约束。"
     "新审批请求绑定具体连接的操作系统生命周期锁，连接关闭或进程退出后不能继续显示或回答。"
     "过深的计划或组员配置 JSON 返回结构化输入错误，不开始派工。"
     "完整证据、有限纠正和已有模型策略保持一致。"),
    (V2, "连接结束后停用迟到请求",
     "迟到落盘的请求不会因缺少后台清理而永久等待；并发状态查询使用共享探测锁。"
     "旧版请求格式保持兼容，其他活动连接的请求不受影响。"
     "同时包含规划与汇总恢复避免重复派发，以及命令行深层 JSON 的输入错误修复。"),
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
        notes = (f"[下载 {path.name}]({base}/releases/download/{tag}/{path.name}) · "
                 f"[另一版 {other[0]} {other[1]}]({base}/releases/tag/{other[1]})\n\n"
                 f"{summary}\n\n## 安装与升级\n\n升级前备份本地修改。把 ZIP 解压到已安装目录以外，"
                 f"在解压出的 `{name}` 目录中运行以下命令，完成后{restart}。\n\n"
                 f"```sh\npython -X utf8 scripts/{installer}\n```\n\n"
                 f"SHA-256 `{digest}`\n\n[使用说明]({base}/blob/{tag}/README.md) · "
                 f"[更新记录与验收范围]({base}/blob/{tag}/CHANGELOG.md#恢复可见性与请求生命周期)\n")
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
                "--latest" if tag == RELEASES[-1][0] else "--latest=false")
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
        publish_all(items)


if __name__ == "__main__":
    main()
