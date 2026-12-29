"""Measure V1 input serialization only, with no host, RPC, outputs or inferred token counts."""
import argparse
import json
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).resolve().parent / ".." / folder) for folder in ("scripts", "tools")]
import develop
from ten_task_fixture import plan


def measure(count, version):
    data = plan()
    data["tasks"] = data["tasks"][:count]
    wave = develop.parse_plan(data)
    tasks = wave["tasks"]
    before = {task["files"][0]: None for task in tasks}
    # Fixed placeholders size the wire format. They are neither model replies nor accepted answers.
    proposals = {task["id"]: {"outcome": "edit", "summary": "Serialization sample", "edits": [
        {"path": task["files"][0], "before": "", "after": '{"result":null}'}]} for task in tasks}
    snapshot = develop.snapshot_fingerprints(before, {k: develop.sha(b'{"result":null}') for k in before})
    batch = develop.review_batch(proposals, tasks, version)
    pairs = []
    sizes = {"author": 0, "review": 0}
    indexed = 0
    fetch_bytes = 0
    for i, task in enumerate(tasks):
        author = develop.worker_title("fixture", task) + "\n" + develop.author_prompt(
            wave, task, before, "", "/draft/" + task["id"], version=version, baseline=before)
        review = develop.review_for(batch, wave, task, snapshot, "/draft/" + tasks[(i+1) % count]["id"], version)
        for stage, text, schema in (("author", author, develop.PROPOSAL), ("review", review, develop.REVIEW)):
            payload = json.loads(text[text.index('{"team_plan":'):])
            key = "your_assignment" if stage == "author" else "review_assignment"
            if (payload[key] != task or payload["team_plan"]["acceptance"] != wave["acceptance"]
                    or payload["team_plan"]["goal"] != wave["goal"]):
                raise ValueError("Primary assignment or global constraints changed")
            sizes[stage] += len(text.encode("utf-8"))
            pairs.append((text, json.dumps(schema, ensure_ascii=False, separators=(",", ":"))))
        if payload["proposal"] != proposals[task["id"]] or payload["snapshot"]["candidate_sha256"] != snapshot["candidate_sha256"]:
            raise ValueError("Primary candidate changed")
        for row in payload["team_plan"]["tasks"]:
            key = row["id"]
            offset = payload["neighbors"][key].get("offset")
            if offset is None:
                continue
            ref = payload["index_sha256"]
            indexed += 1
            chunks = []
            while offset is not None:
                page = batch.read({"sha256": ref, "offset": offset})
                fetch_bytes += len(page.encode("utf-8"))
                part = json.loads(page)
                chunks.append(part["text"])
                offset = part["next_offset"]
            body = "".join(chunks)
            expected = next(t for t in tasks if t["id"] == key)
            if develop.sha(body.encode()) != part["item_sha256"] or json.loads(body) != dict(assignment=expected, proposal=proposals[key]):
                raise ValueError("Incomplete independent neighbor")
    return {"tasks": count, "template": version, "initial_prompt_bytes": sum(sizes.values()),
            "author_bytes": sizes["author"], "review_bytes": sizes["review"],
            "indexed_neighbors": indexed, "all_indexed_reply_bytes": fetch_bytes}, pairs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", choices=(5, 6), type=int,
                        help="Emit prompt/schema pairs for the ten-task offline reference tokenizer")
    args = parser.parse_args()
    if args.pairs:
        print(json.dumps(measure(10, args.pairs)[1]))
    else:
        # V5 at ten is a template-only counterfactual, never a runnable v1.6.28 wave.
        for count in (5, 8, 10):
            for version in (5, 6):
                print(json.dumps(measure(count, version)[0]))


if __name__ == "__main__":
    main()
