"""Emit identical task inputs or check one isolated output directory offline.

Run with python -I -B tools/ten_task_fixture.py plan. Send just that JSON to
either the serial worker or develop.py --plan -. Use a fresh empty workspace
per run and keep the plan, checker, logs and run directory outside it. Finish
with python -I -B tools/ten_task_fixture.py verify WORKSPACE.
"""
import argparse
import json
import os
from pathlib import Path
import stat
import sys


_CASES = (
    ("摄氏温度 [-40,0,15,100] 按 F=C×9/5+32 转为华氏温度。",
     "原序整数数组，保留负温。", [-40, 32, 59, 212]),
    ('按品类合计变动 [["B",5],["A",7],["B",-5],["A",-2]]。',
     "品类到整数的对象，合计为零的品类也要保留。", {"A": 5, "B": 0}),
    ('将 [" A ","a","B",""," b ","C"] 去首尾空格、转小写、去空、去重。',
     "返回字符串数组，保留首次出现的顺序。", ["a", "b", "c"]),
    ("按公历判断 [1900,2000,2023,2024] 是否为闰年。",
     "原序布尔数组，考虑整百年份。", [False, True, False, True]),
    ("合并相交的闭区间 [[9,10],[3,5],[1,3],[4,7],[12,12]]。",
     "按左端点升序返回整数区间数组，端点重合算相交，保留孤立单点。", [[1, 7], [9, 10], [12, 12]]),
    ('按分数从高到低排列 [["c",8],["a",0],["b",8],["d",5]]。',
     "只返回姓名数组，同分按姓名升序。", ["b", "c", "d", "a"]),
    ("金额 [0,5,15,21] 单位为分，分别打九折。",
     "原序整数数组，每项四舍五入到分，恰好半分向上取整。", [0, 5, 14, 19]),
    ("从 23:58:30 到次日 00:02:15 经过多少秒？",
     "返回整数，按一天 24 小时计算。", 225),
    ('对字符串 "AA🐈🐈A" 进行连续段编码。',
     "按原序返回 [字符,整数次数] 数组，分开的同字符不合并。", [["A", 2], ["🐈", 2], ["A", 1]]),
    ("转置矩阵 [[0,null,2],[3,4,null]]。",
     "返回二维数组，零和 null 分别保留。", [[0, 3], [None, 4], [2, None]]),
)


def plan(*, pilot=False):
    """Return a fresh V1 plan without the answer key or host-specific fields."""
    return {
        "goal": "分别计算两项独立输入，每人只完成所分配的任务。" if pilot else "分别计算十项独立输入，每人只完成所分配的任务。",
        "acceptance": [
            "空工作区根目录只交付指定文件，不创建其他条目。每份为独立普通文件，无链接，不超过 1024 字节。",
            '每份为无 BOM 的 UTF-8 JSON，格式为 {"result":答案}，禁止重复键、额外字段或说明文字。',
            "严格区分整数、布尔值、字符串和 null，遵守各项的数组顺序。",
        ],
        "tasks": [
            {"id": f"t{i:02}", "goal": goal, "files": [f"t{i:02}.json"], "acceptance": [criterion]}
            for i, (goal, criterion, _) in enumerate(_CASES[:2] if pilot else _CASES, 1)
        ],
    }


def _plain(info):
    return not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _read(path):
    info = path.lstat()
    if not (_plain(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1024):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        current = os.fstat(stream.fileno())
        if not os.path.samestat(info, current) or current.st_nlink != 1:
            return None
        raw = stream.read(1025)
    return raw if len(raw) <= 1024 else None


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def _invalid(value):
    raise ValueError("Non-finite number")


def _canonical(value):
    # Recursively distinguish true from 1 and 1.0. Reject overflow and unpaired surrogates.
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _check(path, expected):
    checks = {"file": False, "json": False, "answer": False}
    try:
        raw = _read(path)
        if raw is None:
            return checks
        checks["file"] = True
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
        if isinstance(data, dict) and data.keys() == {"result"}:
            value = _canonical(data["result"])
            checks["json"] = True
            checks["answer"] = value == _canonical(expected)
    except (OSError, ValueError, RecursionError):
        pass
    return checks


def verify(workspace, *, pilot=False):
    """Score three checks per task plus one workspace-wide output restriction."""
    root = Path(workspace)
    expected = {f"t{i:02}.json": answer for i, (_, _, answer) in enumerate(_CASES[:2] if pilot else _CASES, 1)}
    names = set()
    clean = False
    try:
        info = root.lstat()
        if stat.S_ISDIR(info.st_mode) and _plain(info):
            with os.scandir(root) as entries:
                clean = True
                for entry in entries:
                    if entry.name in expected:
                        names.add(entry.name)
                    else:
                        clean = False
    except OSError:
        names.clear()
        clean = False
    tasks = {Path(name).stem: (_check(root / name, answer) if name in names else
                               {"file": False, "json": False, "answer": False})
             for name, answer in expected.items()}
    passed = sum(all(checks.values()) for checks in tasks.values())
    constraints = sum(sum(checks.values()) for checks in tasks.values()) + int(clean)
    return {"ok": clean and passed == len(tasks), "passed": passed, "total": len(tasks),
            "constraints_passed": constraints, "constraints_total": 3 * len(tasks) + 1,
            "only_expected_paths": clean, "tasks": tasks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    emit, score = commands.add_parser("plan"), commands.add_parser("verify")
    score.add_argument("workspace", type=Path)
    for command in (emit, score):
        command.add_argument("--pilot", action="store_true", help="Use only the first two tasks and seven checks")
    args = parser.parse_args()
    result = plan(pilot=args.pilot) if args.action == "plan" else verify(args.workspace, pilot=args.pilot)
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    return int(args.action == "verify" and not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
