"""Measure synthetic dispatch prompts and output schemas, excluding host overhead and replies.

Run this script from either checkout to compare the same scenarios. No live model
calls. Optional --tokens uses tiktoken with o200k_base for a reference count.
"""
import argparse
import json
from pathlib import Path
import sys
import tempfile

sys.path[:0] = [str(Path.cwd() / folder) for folder in ("scripts", "tests")]
from measure_reviews import sample_wave
from test_research_reliability import Host, review, route, work
import auto
import auto_run
import develop
import dsh_work


def rule_table(owner):
    # Distinct bounded edits, no shared paths. Count the initial prompts only,
    # not optional reads (tool calls and replies depend on the real reviewer).
    return "".join(f"{owner} item={i:03d} limit={10+i:03d} units\n" for i in range(60))


def wave(driver, count, length, *, replacement=None):
    directory, batches = sample_wave(driver, count, length, replacement=replacement)
    # Normalize only the synthetic scratch prefix so both revisions use the same path.
    prefix = json.dumps(directory, ensure_ascii=False)[1:-1]
    for prompts, schema in batches:
        for prompt in prompts.values():
            yield prompt.replace(prefix, "/demo"), auto_run.encode(schema)


def research(count):
    pairs = []

    class Capture(Host):
        team_members = True

        def run_turns(self, prompts, **options):
            schema = auto_run.encode(options["output_schema"])
            for prompt in prompts.values():
                # The run-specific fingerprint includes the temporary workspace.
                pairs.append(("dispatch-" + prompt.split("-", 1)[1], schema))
            return super().run_turns(prompts, **options)

    def answer(data):
        context = data["context"]
        return review(context) if "submission" in context else work(context)

    with tempfile.TemporaryDirectory() as tmp:
        plan = auto.normalize({"goal": "Compare", "acceptance": "Check evidence",
                               "routes": [route(f"r{i}") for i in range(count)]}, Path(tmp))
        result = auto_run.run(plan, Path(tmp), Capture(answer), timeout_seconds=90)
        if result["status"] != "completed" or len(pairs) != count * 2:
            raise RuntimeError("Incomplete research fixture")
    return pairs


def scenarios():
    for count in (2, 4, 8):
        for driver in (develop, dsh_work):
            yield f"{driver.__name__}-{count}", list(wave(driver, count, 100))
            yield f"{driver.__name__}-table-{count}", list(wave(driver, count, 0, replacement=rule_table))
    for count in (2, 16, 64):
        yield f"research-{count}", research(count)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokens", action="store_true", help="Count with o200k_base (requires tiktoken)")
    args = parser.parse_args()
    if args.tokens:
        import tiktoken
        tokenizer = tiktoken.get_encoding("o200k_base")
        size = lambda text: len(tokenizer.encode_ordinary(text))
    else:
        size = len
    print("scenario,turns,unit,prompts,output_schemas,total")
    for name, pairs in scenarios():
        prompts = sum(size(text) for text, _ in pairs)
        schemas = sum(size(text) for _, text in pairs)
        print(name, len(pairs), "o200k_base" if args.tokens else "characters",
              prompts, schemas, prompts + schemas, sep=",")


if __name__ == "__main__":
    main()
