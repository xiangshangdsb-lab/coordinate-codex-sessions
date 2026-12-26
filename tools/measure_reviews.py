"""Total characters in a single review round, measured before any RPC encoding."""
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import Mock

sys.path.insert(0, str(Path.cwd() / "scripts"))
import develop
import dsh_work


def sample_wave(driver, workers, length, *, replacement=None):
    labels = [f"owner{i}" for i in range(workers)]
    tasks = [{"id": key, "files": [key + ".txt"], "goal": "Update " + key} for key in labels]
    plan = driver.parse_plan({"goal": "Revise rules", "tasks": tasks})
    before = {task["files"][0]: b"old" for task in tasks}
    roots = [f"fixture-{i}" for i in range(workers)]
    author_outputs = {
        peer: json.dumps({"outcome": "edit", "summary": "One replacement", "edits": [
            {"path": task["files"][0], "before": "old",
             "after": replacement(task["id"]) if replacement else "x" * length},
        ]}) for peer, task in zip(roots, tasks)
    }
    reviews = dict.fromkeys(roots, json.dumps({"approved": True, "reason": "Checked"}))
    rpc = Mock(profiles={}, permissions={})
    rpc.start_root.side_effect = roots
    rpc.run_turns.side_effect = [author_outputs, reviews]
    extra = {"project": "demo"} if driver is develop else {}
    with tempfile.TemporaryDirectory() as tmp:
        driver.collaborate(rpc, plan, before, Path(tmp), time.monotonic() + 10, {}, **extra)
        return tmp, [(call.args[0], call.args[2]) for call in rpc.run_turns.call_args_list]


def measure(driver, workers, length):
    _, batches = sample_wave(driver, workers, length)
    review_prompts, _ = batches[1]
    sizes = [len(text) for text in review_prompts.values()]
    return [driver.__name__, workers, length, sum(sizes), max(sizes)]


if __name__ == "__main__":
    print("driver,workers,replacement_characters_each,round_characters,longest_prompt_characters")
    for count in (2, 4, 8):
        for driver in (develop, dsh_work):
            print(*measure(driver, count, 20000), sep=",")
