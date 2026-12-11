"""Check the declared ZIPs offline, or publish them with gh and verify their bytes."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
REPO = "xiangshangdsb-lab/coordinate-codex-sessions"
PREVIOUS = "080de1a2314341f0c7ff1b4ee7e8e626f46ae907"
DECEMBER_10_RELEASE = "598faa6339f2444e7b01a10efd2f04204b423d9b"
# Tag, source commit (None = current release commit), title, release summary.
RELEASES = [
    ("v1.5.3", PREVIOUS, "重装保护与互审恢复",
     "保护本地修改，保留断流前的复核意见和封存的测试退出码。大提案可分页复查，调研支持单独重试汇总。"),
    ("v2.2.3", PREVIOUS, "验收时序与事务恢复",
     "项目再次写入后需要重新验收。支持按原编号追踪已启动的任务，恢复后重新核对父子回执。"),
    ("v1.5.4", DECEMBER_10_RELEASE, "独立修订与调研报告纠正",
     "作者分别计算修订次数。被退回的旧结论不再标为采纳，汇总续跑保留组员记录。加强备份核对与配置切换。"),
    ("v2.2.4", DECEMBER_10_RELEASE, "调研回执同步与安装升级",
     "按原任务编号同步重试后的汇总结论，恢复时核对原始复核意见。统一源码和 ZIP 安装，保留本地桌面配置。"),
    ("v1.5.5", None, "一次性测试写锁与桌面收尾",
     "已核实结束的测试会话遇到短暂残留的写锁标记时，在有限预算内复查；真实占用继续保留待处理。补充桌面 Recents 残留标题的原生归档步骤。真实 Codex Desktop 复测完成分工、独立互审、项目测试及指定会话清理。"),
    ("v2.2.5", None, "同步一次性测试收尾工具",
     "安装包同步共享的一次性测试清理工具与收尾说明。已运行离线回归及 ZIP 安装升级验证；本次桌面实测覆盖 Codex Team。"),
]


def check(ok, hint):
    if not ok:
        raise ValueError(hint)


def packages():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    for tag, commit, subtitle, summary in RELEASES:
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
        notes = (f"{summary}\n\n将安装包解压到已安装目录以外，在解压后的技能目录运行 "
                 f"`python -X utf8 scripts/{installer}`，随后开启新聊天。升级前请备份本地修改。\n\n"
                 f"SHA-256 `{digest}`\n\n[更新说明](https://github.com/{REPO}/blob/{tag}/CHANGELOG.md)\n")
        yield tag, commit, path, title, notes, digest


def cli(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True, encoding="utf-8").strip()


def publish(package, head, tags, releases):
    tag, commit, path, title, notes, digest = package
    target = commit or head
    if tag in tags:
        actual = cli("gh", "api", f"repos/{REPO}/commits/{tag}", "--jq", ".sha")
        check(actual == target, f"{tag} already points to another commit")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="Publish missing GitHub releases after validation")
    args = parser.parse_args()
    items = list(packages())
    for tag, _, path, _, _, digest in items:
        print(tag, path.name, digest, flush=True)
    if not args.publish:
        return
    head = cli("git", "rev-parse", "HEAD")
    tags = set(cli("gh", "api", f"repos/{REPO}/tags", "--paginate", "--jq", ".[].name").splitlines())
    releases = set(cli("gh", "api", f"repos/{REPO}/releases", "--paginate", "--jq", ".[].tag_name").splitlines())
    errors = []
    for item in items:
        try:
            tag, commit, path = item[:3]
            original = subprocess.check_output(["git", "show", f"{commit or head}:{path.relative_to(ROOT).as_posix()}"],
                                               cwd=ROOT)
            check(original == path.read_bytes(), f"{tag} package differs from its target commit")
            publish(item, head, tags, releases)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            errors.append(tag)
            print(tag, str(exc), file=sys.stderr)
    if errors:
        raise SystemExit("Unverified releases: " + ", ".join(errors))


if __name__ == "__main__":
    main()
