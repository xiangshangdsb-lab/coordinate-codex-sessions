"""Size deterministic V1 prompt/schema pairs. Larger legacy runs are template projections only."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / name) for name in ("scripts", "tools")]
import develop as dev
from ten_task_fixture import plan


def inputs(n, graph):
    raw = plan()
    if n > 10:
        raw["goal"] = f"分别处理 {n} 个独立输入。"
    tasks = raw["tasks"] = [dict(raw["tasks"][i % 10], id=f"t{i+1:02}", files=[f"t{i+1:02}.json"])
                            for i in range(n)]
    if graph:
        raw["goal"] = "按每项的验收条件处理输入，核对直接依赖。"
        for i, task in enumerate(tasks):
            task["depends_on"] = [tasks[i - 1]["id"]] if i % 4 == 3 else []
    return dev.parse_plan(raw)


def collect(n, *, graph=False, current=True):
    team = inputs(n, graph)
    tasks = team["tasks"]
    version = dev.template_version(team)
    catalog = current and dev.wave_version(team) == dev.CATALOG_VERSION
    baseline = {t["files"][0]: None for t in tasks}
    proposals = {t["id"]: dict(outcome="edit", summary="Serialization sample", edits=[
        dict(path=t["files"][0], before="", after='{"result":null}')]) for t in tasks}
    proposals = {k: proposals[k] for batch in dev.author_batches(tasks) for k in batch}
    snapshot = dev.snapshot_fingerprints(baseline, {k: dev.sha(b'{"result":null}') for k in baseline})
    authors = dev.TeamCatalog(team) if catalog else None
    reviews = dev.TeamCatalog(team, proposals) if catalog else dev.review_batch(proposals, tasks, version)
    pairs, directory, records = [], [], []

    def fetch(batch, digest, offset, log):
        parts = []
        while offset is not None:
            reply = batch.read(dict(sha256=digest, offset=offset))
            log.append([reply, ""])
            page = json.loads(reply)
            parts.append(page["text"])
            offset = page["next_offset"]
        body = "".join(parts)
        if dev.sha(body.encode()) != page["item_sha256"]:
            raise ValueError("Unexpected page digest")
        return json.loads(body)

    for i, task in enumerate(tasks):
        key = task["id"]
        author = dev.worker_title("fixture", task) + "\n" + dev.author_prompt(
            team, task, baseline, "", "/draft/" + key, version=version, baseline=baseline, catalog=authors,
            upstream={k: proposals[k] for k in task.get("depends_on", [])})
        review = dev.review_for(reviews, team, task, snapshot, "/draft/" + tasks[(i+1) % n]["id"], version)
        for text, schema, field in ((author, dev.PROPOSAL, "your_assignment"), (review, dev.REVIEW, "review_assignment")):
            payload = json.loads(text[text.index('{"team_plan":'):])
            view = payload["team_plan"]
            if payload[field] != task or view["goal"] != team["goal"] or view["acceptance"] != team["acceptance"]:
                raise ValueError("Primary assignment or global constraints changed")
            pairs.append([text, json.dumps(schema, ensure_ascii=False, separators=(",", ":"))])
        if payload["proposal"] != proposals[key] or payload["snapshot"]["candidate_sha256"] != snapshot["candidate_sha256"]:
            raise ValueError("Primary candidate changed")
    # One complete directory traversal plus all records per stage. Other reads
    # are linear combinations of these counts for the independent fixture.
    if catalog:
        for batch in (authors, reviews):
            rows = fetch(batch, batch.index_sha256, 0, directory)
            for row, task in zip(rows, tasks):
                expected = dict(assignment=task)
                if batch is reviews:
                    expected.update(proposal=proposals[task["id"]])
                if fetch(batch, batch.index_sha256, row["offset"], records) != expected:
                    raise ValueError("Catalog item differs from source")
            if len(rows) != n:
                raise ValueError("Incomplete catalog")
    return pairs, directory, records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ranks", type=Path, help="Optional SHA-256 checked o200k_base ranks")
    parser.add_argument("--sizes", type=int, nargs="+", default=[2, 10, 32, 64, 128])
    args = parser.parse_args()
    for n in args.sizes:
        for graph in (False, True):
            for current in (False, True):
                groups = collect(n, graph=graph, current=current)
                result = dict(tasks=n, graph=graph, current=current,
                              initial_bytes=sum(len(t.encode()) for t, _ in groups[0]))
                if args.ranks:
                    def count(items):
                        if not items:
                            return 0
                        cmd = ["node", str(Path(__file__).with_name("count_o200k.cjs")), str(args.ranks)]
                        return json.loads(subprocess.check_output(cmd, input=json.dumps(items).encode()))["total"]
                    result.update(tokens=count(groups[0]), directory=count(groups[1]), records=count(groups[2]))
                print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
