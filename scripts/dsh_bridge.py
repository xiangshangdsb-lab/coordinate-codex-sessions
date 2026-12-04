"""Execute one workspace-bound request from the DSH coordination tool."""

import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys

from auto import load, nonempty, run_lock, write_json
from peer_interaction import pending_requests, respond
from worker_models import options


def start(root, directory, spec):
    if not isinstance(spec, dict):
        raise ValueError("Expected a JSON request")
    mode = spec.get("mode")
    goal = nonempty(spec.get("goal"), "goal")
    profile = options(spec.get("profile", {}))
    host_mode = spec.get("host_mode")
    if mode == "edit":
        from dsh_work import main as work, parse_plan
        plan = parse_plan({"goal": goal, "tasks": spec.get("tasks"), "profile": profile})
    elif mode == "research":
        peers, routes = spec.get("peers", 2), spec.get("routes")
        if type(peers) is not int or not 2 <= peers <= 8:
            raise ValueError("peers must be 2–8")
        if routes is not None and (type(routes) is not int or not 1 <= routes <= 128):
            raise ValueError("routes must be 1–128")
    else:
        raise ValueError("Choose edit or research")

    record = {"workspace": str(root), "run_id": directory.name, "mode": mode,
              "status": "running", "workers": []}
    write_json(directory / "receipt.json", record)
    if mode == "edit":
        plan_file = directory / "plan.json"
        write_json(plan_file, plan)
        child = directory / "work"
        with redirect_stdout(io.StringIO()):
            code = work(["--workspace", str(root), "--run-dir", str(child), "--plan", str(plan_file)],
                        interaction_dir=directory / "interactions", host_mode=host_mode)
        if not (child / "result.json").is_file():
            raise ValueError("Codex work driver did not produce a result")
        result = load(child / "result.json")
        record.update(status=result["status"], workers=result.get("workers", []),
                      changed_files=result.get("changed_files", []), evidence=result.get("evidence", {}),
                      result_file=str(child / "result.json"))
        if code or record["status"] != "applied":
            record.update(status="failed", error=(result.get("error") or "Edit wave did not finish")[:4000])
            write_json(directory / "receipt.json", record)
            return record
        record["verification"] = "Run the requested project tests from DSH before final delivery."
    else:
        from auto import main as research
        arguments = ["--workspace", str(root), "--runs-root", str(directory / "analysis"),
                     "--peers", str(peers), "--goal", goal]
        if routes is not None:
            arguments += ["--routes", str(routes)]
        for key, value in profile.items():
            arguments += ["--" + key, value]
        if "peer_profiles" in spec:
            arguments += ["--peer-profiles", json.dumps(spec["peer_profiles"])]
        code, summary = research(arguments, interaction_dir=directory / "interactions", host_mode=host_mode)
        if code and not summary.get("result_file"):
            raise ValueError(summary.get("message") or summary["status"])
        result = load(Path(summary["result_file"]))
        record.update(status=result["status"], workers=result.get("peers", []),
                      result_file=summary["result_file"], report_file=summary["report_file"])
        if code:
            record.update(status="failed", error=(summary.get("message") or summary["status"])[:4000])
        else:
            record.update(conclusion=result["synthesis"]["conclusion"], limits=result["synthesis"]["limits"])
    write_json(directory / "receipt.json", record)
    return record


def status(root, directory):
    receipt = load(directory / "receipt.json")
    if Path(receipt["workspace"]) != root:
        raise ValueError("This run belongs to another workspace")
    if receipt["status"] == "running":
        try:
            with run_lock(directory):
                receipt = load(directory / "receipt.json")
                if receipt["status"] == "running":
                    receipt.update(status="interrupted", error="The DSH bridge stopped before issuing a final receipt.")
        except ValueError:
            pass  # The worker process still holds the lock.
        if receipt["mode"] == "edit":
            progress = directory / "work" / "progress.json"
            if progress.is_file():
                item = load(progress)
                receipt.update(workers=item.get("workers", []), phase=item.get("status"))
        if receipt["status"] == "running":
            receipt["requests"] = pending_requests(directory / "interactions")[:8]
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true")
    action.add_argument("--respond", help="Forward a JSON response to a pending request from this run")
    args = parser.parse_args()
    owned = False
    try:
        root = args.workspace.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Expected a project directory")
        directory = args.run_dir.resolve()
        if args.status:
            result = status(root, directory)
        elif args.respond:
            if status(root, directory)["status"] != "running":
                raise ValueError("This run is no longer waiting for peer input")
            raw = sys.stdin.buffer.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise ValueError("DSH response exceeds 256 KiB")
            respond(directory / "interactions", args.respond, json.loads(raw))
            result = {"status": "submitted", "request_id": args.respond}
        else:
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            owned = True
            raw = sys.stdin.buffer.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("DSH request exceeds 1 MiB")
            with run_lock(directory):
                result = start(root, directory, json.loads(raw.decode("utf-8-sig")))
    except (Exception, KeyboardInterrupt) as error:
        result = {"status": "failed", "error": (str(error) or type(error).__name__)[:4000]}
        if owned:
            previous = directory / "receipt.json"
            if previous.is_file():
                result = {**load(previous), **result}
            result.update(workspace=str(root), run_id=directory.name)
            write_json(directory / "receipt.json", result)
    # Preserve the full record on disk; bound the copy sent through DSH's tool channel.
    view = dict(result)
    if "conclusion" in view:
        view["conclusion"] = view["conclusion"][:6000]
        view["limits"] = [str(item)[:500] for item in view["limits"][:16]]
    if "evidence" in view:
        view["evidence"] = {k: {a: b[:600] if isinstance(b, str) else b for a, b in v.items()}
                            for k, v in view["evidence"].items()}
        view["changed_files"] = view["changed_files"][:32]
        view["changed_file_count"] = len(result["changed_files"])
    print(json.dumps(view, ensure_ascii=False), flush=True)
    return int(result["status"] in {"failed", "interrupted"})


if __name__ == "__main__":
    raise SystemExit(main())
