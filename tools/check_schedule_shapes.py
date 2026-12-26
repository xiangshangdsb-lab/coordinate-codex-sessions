"""Deterministic synthetic extreme graphs, including replay and independent review."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import random
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time

ACTORS = "abcdefgh"
NAMES = [f"r{i:03}" for i in range(128)]
SHAPES = ("chain", "fanin", "fanout", "diamond", "hot_actor", "hot_resource", "random")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def graph(shape, seed):
    from test_research_reliability import route
    rng = random.Random(seed)
    routes = []
    for i, name in enumerate(NAMES):
        actor = ACTORS[i % len(ACTORS)]
        deps = []
        options = {}
        if shape == "chain" and i:
            deps = [NAMES[i - 1]]
        elif shape == "fanout" and i:
            deps = NAMES[:1]
        elif shape == "fanin" and i == 127:
            deps = NAMES[:-1]
        elif shape == "diamond" and i:
            deps = NAMES[:1] if i < 127 else NAMES[1:-1]
        elif shape == "hot_actor":
            actor = "h" if i % 8 else ACTORS[(i // 8) % 7]
        elif shape == "hot_resource":
            options["resource"] = ["hot"] if i % 8 else [f"cold{i}"]
        elif shape == "random":
            actor = rng.choice(ACTORS)
            deps = rng.sample(NAMES[:i], k=min(i, rng.randrange(9)))
        routes.append(route(name, deps, assignee=actor, **options))
    return routes


def exercise(folder, shape, seed):
    import auto
    import auto_run
    from test_research_reliability import Host, review, work

    routes = graph(shape, seed)
    by_name = {r["id"]: r for r in routes}
    plan = auto.normalize(dict(goal="Compare", acceptance="Review", routes=routes,
                               peers=[{"alias": a} for a in ACTORS]), folder)
    visits = Counter()

    def answer(item):
        ctx = item["context"]
        name = item["route"]["id"]
        incoming = ctx["cross_route_context"]
        require(sorted(x["from_route"] for x in incoming) == sorted(by_name[name].get("depends", [])),
                "Missing prerequisite")
        for row in incoming:
            require(row["review_state"] == "accepted"
                    and row["findings"] == "原文😀" + row["from_route"]
                    and row["evidence"][0]["observation"] == row["findings"], "Evidence mismatch")
        expected = work(ctx, findings="原文😀" + name)
        if "submission" in ctx:
            require(ctx["submission"] == expected, "Wrong review submission")
            visits[name, "review"] += 1
            return review(ctx)
        visits[name, "work"] += 1
        return expected

    peer = Host(answer)
    start, cpu = time.perf_counter(), time.process_time()
    result = auto_run.run(plan, folder, peer, timeout_seconds=240)
    wall_ms, cpu_ms = (time.perf_counter() - start) * 1000, (time.process_time() - cpu) * 1000
    require(result["status"] == "completed" and len(result["routes"]) == 128, "Incomplete graph")
    require(visits == Counter((name, stage) for name in NAMES for stage in ("work", "review")),
            "Missing or duplicate action")
    require(all(r["owner"] == by_name[r["id"]]["assignee"] and r["reviewer"] != r["owner"]
                and r["attempt"] == 1 for r in result["routes"]), "Actor, review or attempt mismatch")
    replay = Host(lambda _: require(False, "Unexpected host action on replay"))
    again = auto_run.run(plan, folder, replay, timeout_seconds=60)
    require(not replay.prompts and again["routes"] == result["routes"]
            and again["discussion"] == result["discussion"], "Replay changed results")
    path = folder / "board.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                and not db.execute("PRAGMA foreign_key_check").fetchall(), "Invalid board")
        require(db.execute("SELECT count(*) FROM dispatches WHERE state='applied' AND sends=1").fetchone()[0]
                == len(peer.prompts) == len(peer.turns) == 256, "Lost delivery")
    data = json.dumps([peer.prompts, result["routes"], result["discussion"]], sort_keys=True)
    return dict(synthetic=True, seed=seed, shape=shape, turns=len(peer.turns), db_bytes=path.stat().st_size,
                sha256=hashlib.sha256(data.encode()).hexdigest(), elapsed_ms=round(wall_ms, 3),
                cpu_ms=round(cpu_ms, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--seed", type=int, default=147)
    args = parser.parse_args()
    sys.path[:0] = [str(args.root.resolve() / directory) for directory in ("scripts", "tests")]
    for shape in SHAPES:
        with TemporaryDirectory() as tmp:
            print(json.dumps(exercise(Path(tmp).resolve(), shape, args.seed)), flush=True)


if __name__ == "__main__":
    main()
