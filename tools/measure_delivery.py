"""Replay the same receipt gaps across two checkouts. No real host or model."""
import argparse
import json
from pathlib import Path
from statistics import median
import sys

import measure_efficiency as metrics
from measure_efficiency import require

ROOT = "88888888-8888-4888-8888-888888888888"


def lost_receipt(folder, traffic, correction, ack):
    goal = "Keep every constraint. 约束\n" * 1000 + "END-GOAL"
    evidence = "line 证据\n" * 900 + "END-EVIDENCE"
    plan = {"goal": goal, "acceptance": "Check", "peers": [{"alias": "a"}]}
    report = {"peers": [{"alias": "a", "thread_id": ROOT}], "routes": [
        {"id": "one", "result": "ok", "evidence": evidence, "review": {"verdict": "accept"}}]}
    answer = {"conclusion": "Saved", "basis": [{"route": "one", "finding": "Checked"}], "limits": []}
    first = "coordination-summary-run-1"
    target = "coordination-summary-run-2" if correction else first
    writes = []

    class Host:
        team_members = True
        supports_dispatch_events = True
        dispatch_event = None
        roots = {ROOT}

        def find_turn(self, root, marker, **options):
            require(root == ROOT and marker in (first, target), "Wrong history lookup")
            traffic.counts["history_lookups"] += 1
            if marker != target:
                return dict(turn_id="first", status="completed", output="{}")
            if attempt == 3:
                return dict(turn_id="missing", status="completed", output=json.dumps(answer))
            return None

        def run_turns(self, prompts, **options):
            text = prompts[ROOT]
            marker = text.partition("\n")[0]
            require("END-GOAL" in text and "END-EVIDENCE" in text, "Missing context")
            require(marker == (first if not writes else target), "Request identity changed")
            if self.dispatch_event:
                self.dispatch_event(ROOT, "sending", None)
            writes.append(marker)
            traffic.record(prompts, options["output_schema"])
            if (ack or marker != target) and self.dispatch_event:
                self.dispatch_event(ROOT, "started", "missing" if marker == target else "first")
            if marker != target:
                return {ROOT: "{}"}
            raise metrics.PeerRPCError("Simulated loss after write")

    for attempt in range(4):
        try:
            result = metrics.auto.synthesize(Host(), plan, report, folder, lambda: 5,
                                             first_summary=attempt == 0)
        except metrics.PeerRPCError:
            if attempt == 3:
                raise
        else:
            require(attempt == 3 and result == answer, "Unexpected summary")
    require(writes.count(target) >= 1, "Request never issued")
    traffic.counts["ambiguous_writes"] = writes.count(target)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    scripts = args.root.resolve() / "scripts"
    if not (scripts / "auto.py").is_file() or args.repeat < 1:
        parser.error("Expected source checkout and a positive repeat count")
    sys.path.insert(0, str(scripts))
    import auto
    from peer_rpc import PeerRPCError
    metrics.auto, metrics.PeerRPCError = auto, PeerRPCError
    for correction in (False, True):
        for ack in (False, True):
            def scenario(folder, traffic):
                return lost_receipt(folder, traffic, correction, ack)
            rows = [metrics.measure(scenario, None) for _ in range(args.repeat)]
            require(all(m == rows[0][0] for m, _ in rows), "Nonrepeatable recovery")
            medians = {}
            for key in rows[0][1]:
                samples = [s[key] for _, s in rows]
                medians[key] = None if None in samples else round(median(samples), 3)
            print(json.dumps(dict(synthetic=True, correction=correction, ack=ack, repeat=args.repeat,
                                  medians=medians, **rows[0][0]), sort_keys=True))


if __name__ == "__main__":
    main()
