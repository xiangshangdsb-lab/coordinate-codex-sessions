"""Stress mixed route scheduling with SQLite and synthetic peers.

Run this same script with --root pointing at each checkout. Each sample builds
a new board, completes it, and replays it once. Timing includes SQL tracing and
the independent safety checks. No models, token counters or paid APIs are used.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from statistics import median
import sys
from uuid import UUID

import measure_efficiency as baseline
from measure_efficiency import require


ALIASES = "abcdefgh"


def route_id(index):
    return f"route{index:03d}"


def evidence(name):
    return "data observations 证据\n" * 220 + name + " END-EVIDENCE"


def route_spec(index, count):
    # Start with independent tasks, then combine chains, forks, and joins.
    # The last route always needs the complete evidence of 16 predecessors.
    name = route_id(index)
    if index < 16:
        dependencies = []
    elif index == count - 1:
        dependencies = list(range(index - 16, index))
    else:
        dependencies = [index - 16]
        if index % 3:
            dependencies.append(index - 13)
        if index >= 32 and index % 2:
            dependencies.append(index - 29)
        if index >= 48 and index % 5 == 0:
            dependencies.append(index - 43)
    resources = []
    if index % 5:
        prefix = "Shared" if index % 2 else "shared"
        resources.append(f"{prefix}-{index % 7}")
    if index % 4 == 0:
        resources.append(f"core-{(index // 4) % 3}")
    route = {
        "id": name,
        "question": "Preserve every condition 约束\n" * 96 + name + " END-QUESTION",
        "deliverable": "Test all paths\n" * 24 + name + " END-DELIVERABLE",
        "acceptance": "Check evidence 约束\n" * 36 + name + " END-ACCEPT",
        "depends": [route_id(i) for i in sorted(dependencies)],
        "resource": resources,
    }
    if index % 3:
        route["assignee"] = ALIASES[(index * 5 + 1) % len(ALIASES)]
    return route


def project(count):
    return {
        "goal": "Keep constraints across all routes 约束\n" * 600 + "END-GOAL",
        "acceptance": "Check each merge 复核\n" * 120 + "END-PROJECT-ACCEPTANCE",
        "routes": [route_spec(i, count) for i in reversed(range(count))],
        "peers": [{"alias": alias} for alias in ALIASES],
    }


def check_resources(path):
    # This read-only snapshot is deliberately separate from traced board SQL.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        collision = db.execute(
            "SELECT r.name FROM resources r JOIN tasks t ON r.task_id=t.id "
            "WHERE t.state='active' GROUP BY r.name HAVING count(*)>1"
        ).fetchone()
        require(collision is None, f"Concurrent active claims on {collision}")


def mixed(folder, traffic, raw):
    routes = {route["id"]: route for route in raw["routes"]}
    count = len(routes)
    metrics = traffic.counts
    metrics["input_plan_sha256"] = baseline.digest(raw)
    metrics.update(
        tasks=count,
        edges=sum(len(route["depends"]) for route in routes.values()),
        assigned=sum("assignee" in route for route in routes.values()),
        resource_tasks=sum(bool(route["resource"]) for route in routes.values()),
        distinct_resources=len({name.casefold() for route in routes.values() for name in route["resource"]}),
    )
    plan = auto.normalize(raw, folder)
    database = folder / "board.sqlite3"
    accepted, authors, markers = set(), {}, set()
    # The fixture Host creates UUIDs sequentially, in participant order.
    actors = {str(UUID(int=i)): alias for i, alias in enumerate(ALIASES, start=1)}

    def answer(data):
        context = data["context"]
        name = data["route"]["id"]
        route = routes[name]
        require(data["goal"] == raw["goal"] and data["acceptance"] == raw["acceptance"]
                and data["route"] == route, f"Project or route constraints changed for {name}")
        metrics["project_and_route_context_checked"] += 1
        incoming = context["cross_route_context"]
        require(sorted(row["from_route"] for row in incoming) == sorted(route["depends"]),
                f"Dependency set changed for {name}")
        for row in incoming:
            source = row["from_route"]
            expected = evidence(source)
            require(source in accepted and row["review_state"] == "accepted",
                    f"Unaccepted dependency {source} for {name}")
            require(row["findings"] == expected and row["evidence"] == [
                {"reference": "fixture", "observation": expected}
            ], f"Dependency evidence changed from {source} to {name}")
            metrics["dependency_evidence_checked"] += 1
        if "submission" in context:
            require(context["worker"] == authors[name] and name not in accepted,
                    f"Invalid or repeated review of {name}")
            require(context["submission"] == work(context, findings=evidence(name)),
                    f"Submission changed before review of {name}")
            metrics["review_submission_checked"] += 1
            accepted.add(name)
            return review(context, note="Independent review " + name + " END-REVIEW")
        require(set(data["known_routes"]) == routes.keys(), f"Incomplete handoff targets for {name}")
        return work(context, findings=evidence(name))

    class Peer(Host):
        team_members = True
        supports_dispatch_events = True
        dispatch_event = None

        def run_turns(self, prompts, **options):
            traffic.record(prompts, options["output_schema"])
            metrics["max_batch"] = max(metrics["max_batch"], len(prompts))
            check_resources(database)
            metrics["resource_snapshot_checks"] += 1
            resources = set()
            for thread, prompt in prompts.items():
                marker, _, body = prompt.partition("\n")
                require(marker not in markers, f"Repeated dispatch {marker}")
                markers.add(marker)
                actor = actors[thread]
                require(body.startswith(f"You are peer {actor} "), f"Prompt addressed to wrong peer {actor}")
                data = json.loads(prompt.partition("Project task: ")[2])
                route = data["route"]
                name = route["id"]
                require(accepted.issuperset(route["depends"]), f"Premature dispatch of {name}")
                if "submission" in data["context"]:
                    require(authors[name] != actor, f"Worker reviewed own submission for {name}")
                else:
                    require(name not in authors and route.get("assignee", actor) == actor,
                            f"Duplicate or misassigned work for {name}")
                    authors[name] = actor
                    for resource in route["resource"]:
                        key = resource.strip().casefold()
                        require(key not in resources, f"Concurrent dispatches on {key}")
                        resources.add(key)
                if self.dispatch_event:
                    self.dispatch_event(thread, "sending", None)
                    self.dispatch_event(thread, "started", "T" + marker.rsplit("-", 1)[-1])
            replies = super().run_turns(prompts, **options)
            if self.dispatch_event:
                for thread, output in replies.items():
                    self.dispatch_event(thread, "verified", output)
            return replies

        def find_turn(self, *args, **kwargs):
            metrics["history_lookups"] += 1
            raise ValueError("Unexpected history lookup in completed replay or healthy dispatch")

    def run():
        return auto_run.run(plan, folder, Peer(answer), timeout_seconds=180, poll_interval=0)

    with baseline.board_metrics(metrics):
        result = run()
        require(result["status"] == "completed", result["message"])
        require(accepted == authors.keys() == routes.keys() and len(result["routes"]) == count
                and len(result["discussion"]) == count, "Missing work or independent reviews")
        for item in result["routes"]:
            name = item["id"]
            require(item["result"] == evidence(name) and item["owner"] == authors[name]
                    and item["reviewer"] != item["owner"], f"Incorrect or unreviewed result for {name}")
            require(item["state"] == "accepted" and item["attempt"] == 1, f"Unexpected retry of {name}")
        replay = run()
        require(replay["status"] == "completed" and replay["routes"] == result["routes"]
                and replay["discussion"] == result["discussion"], "Completed replay changed the results")
        require(len(markers) == len(traffic.calls) == 2 * count and metrics["history_lookups"] == 0,
                "Unexpected host traffic")
    metrics["db_bytes"] = database.stat().st_size
    metrics["max_prompt_chars"] = max(len(prompt) for prompt, _ in traffic.calls)
    return result["routes"], result["discussion"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--routes", type=int, default=128)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if not 32 <= args.routes <= 128 or args.repeat < 1:
        parser.error("Use 32–128 routes and a positive repeat count")
    root = args.root.resolve()
    modules = ("auto", "auto_run", "board", "peer_rpc")
    if (not all((root / "scripts" / f"{module}.py").is_file() for module in modules)
            or not (root / "tests" / "test_research_reliability.py").is_file()):
        parser.error(f"Expected a complete source checkout at {root}")
    sys.path[:0] = [str(root / subdir) for subdir in ("scripts", "tests")]
    global auto, auto_run, Host, review, work
    import auto
    import auto_run
    import board
    from test_research_reliability import Host, review, work

    # Both the probe and its instrumentation must see the selected checkout.
    baseline.auto, baseline.board = auto, board
    raw = project(args.routes)
    rows = [baseline.measure(lambda folder, traffic: mixed(folder, traffic, raw), None)
            for _ in range(args.repeat)]
    metrics = rows[0][0]
    require(all(row == metrics for row, _ in rows), "Nonrepeatable counts or evidence for mixed scheduling")
    medians = {}
    for key in rows[0][1]:
        samples = [sample[key] for _, sample in rows]
        medians[key] = None if None in samples else round(median(samples), 3)
    print(json.dumps(dict(scenario=f"mixed_{args.routes}", repeat=args.repeat, **metrics, medians=medians),
                     sort_keys=True))


if __name__ == "__main__":
    main()
