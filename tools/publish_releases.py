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
    (V1, "刷新后自动核验测试会话",
     "适合直接在 Codex 主聊天中给出开发目标。可用「子主会话」明确发起协作。\n\n"
     "- 仅对已登记的一次性 Windows Desktop 测试执行收尾。逐条核对后归档，"
     "最多尝试刷新 6 次，连续 3 次无残留才确认通过。折叠的其他项目保持原状。\n"
     "- 核查回流条目是否属于本轮。出现新的源记录时撤销原删除凭据，遇到身份冲突时停止。"
     "用原回执执行 `finish` 可复查，保留原测试结果。\n\n"
     "已在 Windows 验证两条真实测试会话的自动收尾，并通过首屏漏报注入验证回流处理。"
     "核验限于观察期间的可见证据，未模拟断电。"),
    (V2, "同步共享测试收尾组件",
     "适合从 DeepSeek Harness 项目聊天发起协作。\n\n"
     "同步两版共用的测试收尾文件和说明。DSH 不登记 V1 测试根，也不触发 V1 的桌面刷新。"
     "保留 DSH 的模型、权限、派工和恢复流程。\n\n"
     "Windows 和 Ubuntu 上核验了独立 ZIP 的安装升级、101 项 Python 用例的合并覆盖及两端各 9 项 Node 测试。"
     "本次未重新验证 DSH Desktop 登录后的真实派工和最终答复。"),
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
                 f"[更新记录与验收范围]({base}/blob/{tag}/CHANGELOG.md#收尾验收)\n")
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
