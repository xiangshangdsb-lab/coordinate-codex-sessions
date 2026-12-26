"""Measure DSH prompts with multiple declared files per worker.

Use the same script with --root pointing at either checkout. Counts include one
author and one review prompt plus the output schema for each worker. They exclude
host context, model replies, tool calls and caching; no live model is contacted.
Each worker changes file0 to 100 characters and declares 1, 8 or 32 frozen files.
"""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace


def measure(work, count, file_count):
    labels = [f"owner{i}" for i in range(count)]
    tasks = [{"id": label, "goal": "Update " + label,
              "files": [f"{label}/file{i}.txt" for i in range(file_count)]}
             for label in labels]
    plan = work.parse_plan({"goal": "Revise independent rules", "tasks": tasks})
    before = {path: b"old" for task in tasks for path in task["files"]}
    roots = iter(labels)
    batches = []

    def turns(prompts, timeout, schema):
        batches.append((prompts, schema))
        if schema == work.REVIEW:
            return dict.fromkeys(prompts, json.dumps({"approved": True, "reason": "Checked"}))
        return {label: json.dumps({"outcome": "edit", "summary": "One replacement", "edits": [
            {"path": f"{label}/file0.txt", "before": "old", "after": "x" * 100}]})
                for label in prompts}

    rpc = SimpleNamespace(start_root=lambda **kwargs: next(roots), run_turns=turns)
    with tempfile.TemporaryDirectory() as tmp:
        changed = work.collaborate(rpc, plan, before, Path(tmp), time.monotonic() + 10, {})
    if len(changed) != count or len(batches) != 2 or any(len(prompts) != count for prompts, _ in batches):
        raise RuntimeError("Incomplete synthetic DSH wave")
    # DSH prompts contain no temporary run paths; fixture names are fixed above.
    authors = sum(len(prompt) for prompt in batches[0][0].values())
    reviews = sum(len(prompt) for prompt in batches[1][0].values())
    schemas = sum(len(prompts) * len(json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
                  for prompts, schema in batches)
    return count, file_count, authors, reviews, schemas, authors + reviews + schemas


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Source checkout to measure")
    args = parser.parse_args()
    root = args.root.resolve()
    if not (root / "scripts" / "dsh_work.py").is_file():
        parser.error("--root must contain scripts/dsh_work.py")
    sys.path.insert(0, str(root / "scripts"))
    import dsh_work

    print("workers,files_per_worker,author_characters,review_characters,schema_characters,total_characters")
    for count in (2, 4, 8):
        for file_count in (1, 8, 32):
            print(*measure(dsh_work, count, file_count), sep=",")


if __name__ == "__main__":
    main()
