"""Run unmodified ZIPs in isolated children against synthetic protected checkpoints."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


def require(ok, diagnostic):
    if not ok:
        raise AssertionError(diagnostic)


def held(folder):
    # Open read/write only for SQLite to recover a possible hot journal.
    with closing(sqlite3.connect(folder / "board.sqlite3")) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Damaged checkpoint")
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "Broken checkpoint references")
        dispatches = db.execute(
            "SELECT state,sends,error,output FROM dispatches ORDER BY id").fetchall()
        require(len(dispatches) == 2 and dispatches[0][:2] == ("sent", 1) and dispatches[0][3] is None
                and dispatches[1] == ("ready", 0, None, None), "Uncommitted result escaped")
        marker = db.execute("SELECT fingerprint FROM automation WHERE id=1").fetchone()[0]
        require(marker.startswith("unbound:"), "Lost binding hold")
        event, = db.execute("SELECT id,detail FROM events WHERE kind='unverified_peer_reply'")
        root, turn, phase = db.execute(
            "SELECT thread_id,turn_id,confirmed FROM dispatch_delivery WHERE dispatch_id=1").fetchone()
        return (dispatches, marker, event, root), (turn, phase)


def interrupt(board, case):
    # A TEMP trigger sees the private permit after the target row changed,
    # before the surrounding writer transaction can restore the plan marker.
    connect = board.connect
    write = {
        "crash-ack": "UPDATE OF turn_id ON main.dispatch_delivery WHEN NEW.turn_id IS NOT NULL",
        "crash-verify": "UPDATE OF answer_sha256 ON main.dispatch_delivery WHEN NEW.answer_sha256 IS NOT NULL",
        "crash-buffer": "UPDATE OF state ON main.dispatches WHEN NEW.state='buffered'",
    }[case]

    def inject(path, mode="rw"):
        conn = connect(path, mode)
        if mode != "ro":
            conn.create_function("interrupt_probe", 0, lambda: os._exit(73))
            conn.execute(f"CREATE TEMP TRIGGER probe AFTER {write} "
                         "AND (SELECT fingerprint FROM automation WHERE id=1)='checking:1' "
                         "BEGIN SELECT interrupt_probe(); END")
        return conn

    board.connect = inject


def probe(source, case, upgrade):
    sys.path.insert(0, str(source / "scripts"))
    import auto
    import auto_run
    import board
    import peer_rpc
    sys.path.insert(0, str(ROOT / "tests"))
    from test_delivery_recovery import Team
    from test_downgrade_guards import LostBinding, history, sample
    for module in (auto, auto_run, board, peer_rpc):
        require(Path(module.__file__).parent == source / "scripts", "Mixed source roots")

    folder = Path.cwd().resolve()
    plan = sample(folder)
    db = folder / "board.sqlite3"

    class Late(Team):
        def run_turns(self, prompts, **options):
            with auto_run.transaction(db) as conn:
                if case == "pause":
                    board.stop(conn, SimpleNamespace(actor="a"))
                elif case == "rotate":
                    conn.execute("UPDATE tasks SET token='new' WHERE id='one'")
                elif case == "inputs":
                    conn.execute("UPDATE dispatches SET inputs='[1]' WHERE id=1")
                else:
                    conn.execute("UPDATE tasks SET lease_until=1 WHERE id='one'")
                    if case == "claim":
                        board.claim(conn, SimpleNamespace(actor="b", task="one", lease_seconds=900))
            thread = next(iter(prompts))
            self.dispatch_event(thread, "sending", None)
            self.sent.append(thread)
            raise peer_rpc.PeerRPCError("Stale delivery")

    if case.startswith("crash-"):
        peer = history(folder)
        interrupt(board, case)
        auto_run.run(plan, folder, peer, timeout_seconds=20, poll_interval=0)
        raise AssertionError("Did not reach the protected write")
    elif case in ("ambiguous", "replay"):
        # Stop at the first send, with neither a start ACK nor a history match.
        class Stop(Team):
            def run_turns(self, prompts, **options):
                root = next(iter(prompts))
                if self.dispatch_event:
                    self.dispatch_event(root, "sending", None)
                self.sent.append(root)
                raise KeyboardInterrupt

        peer = Stop()
        try:
            auto_run.run(plan, folder, peer, timeout_seconds=10, poll_interval=0)
        except KeyboardInterrupt:
            require(case == "ambiguous" and len(peer.sent) == 1, "Ambiguous send replayed")
        except sqlite3.IntegrityError as exc:
            require(case == "replay" and not peer.sent and "cannot be replayed" in str(exc), exc)
        else:
            raise AssertionError("Expected an interrupted or blocked send")
        with auto_run.transaction(db, write=False) as conn:
            require([tuple(r) for r in conn.execute("SELECT state,sends FROM dispatches ORDER BY id")]
                    == [("sent", 1), ("ready", 0)], "Ambiguous send changed")
    elif case == "open":
        # The normal entry point also takes a process lock. Test the SQL
        # boundary directly by leaving a setup-only runner alive across upgrade.
        old = Team()
        runner = auto_run.Run(plan, folder, old, 20, 2, 0)
        runner.setup()
        peers = runner.ensure_peers()
        runner.seed_tasks()
        pending = runner.schedule()
        sys.path.insert(0, str(ROOT / "tools"))
        invoke(upgrade, folder, "lost")
        try:
            runner.dispatch(pending[1:], peers)
        except auto_run.TransportFault as exc:
            require("binding" in str(exc), exc)
        else:
            raise AssertionError("An already-open runner could dispatch a sibling")
        old.turns.update(history(folder, wrong=True).turns)
        with auto_run.transaction(db, write=False) as conn:
            pending = runner.pending(conn, metadata_only=True)
        try:
            runner.dispatch(pending, peers)
        except sqlite3.IntegrityError as exc:
            require("binding" in str(exc), exc)
        else:
            raise AssertionError("An already-open runner could bind the wrong reply")
        require(not old.sent, "Already-open downgrade sent work")
    elif case == "legacy-empty":
        # Old drains stored the same empty ACK with and without a failure.
        class Empty(Team):
            def run_turns(self, prompts, **options):
                root = next(iter(prompts))
                self.dispatch_event(root, "sending", None)
                self.sent.append(root)
                detail = dict(binding_failed=True, reason="Turn binding failed", text="", turn_id="expected-" + root)
                raise peer_rpc.PeerRPCError("Lost ACK", unverified_replies={root: detail},
                                           failed_turns={root: "interrupted"})

        peer = Empty()
        try:
            auto_run.run(plan, folder, peer, timeout_seconds=20, poll_interval=0)
        except sqlite3.IntegrityError as exc:
            require("binding" in str(exc) and len(peer.sent) == 1, exc)
        else:
            raise AssertionError("Expected blocked legacy overwrite")
    elif case == "ambiguous-history":
        peer = history(folder)
        result = auto_run.run(plan, folder, peer, timeout_seconds=20, poll_interval=0)
        require(result["status"] == "transport_error" and not peer.sent,
                "Legacy empty ACK cannot establish that the original turn succeeded")
        held(folder)
    elif case == "lost":
        peer = LostBinding()
        result = auto_run.run(plan, folder, peer, timeout_seconds=20, poll_interval=0)
        require(result["status"] == "transport_error" and len(peer.sent) == 1, "Expected unresolved dispatch")
        with auto_run.transaction(db, write=False) as conn:
            require(conn.execute("SELECT error FROM dispatches WHERE id=1").fetchone()[0].startswith(("unbound:", "guarded:")),
                    "Missing failed binding evidence")
    elif case == "wrong":
        with auto_run.transaction(db, write=False) as conn:
            before = [tuple(r) for r in conn.execute(
                "SELECT state,sends,error,turn_id FROM dispatches "
                "LEFT JOIN dispatch_delivery ON dispatch_id=id ORDER BY id")]
        peer = history(folder, wrong=True)
        try:
            result = auto_run.run(plan, folder, peer, timeout_seconds=20, poll_interval=0)
        except auto_run.AutoRunError as exc:
            require("different plan" in str(exc), exc)
        else:
            require(result["status"] == "transport_error" and not peer.sent,
                    f"Accepted foreign history, status={result['status']} actions={len(peer.sent)}")
        with auto_run.transaction(db, write=False) as conn:
            require([tuple(r) for r in conn.execute(
                "SELECT state,sends,error,turn_id FROM dispatches LEFT JOIN dispatch_delivery ON dispatch_id=id "
                "ORDER BY id")] == before, "Changed unresolved evidence")
    elif case in ("match", "clean", "resume"):
        if case == "resume":
            with auto_run.transaction(db) as conn:
                board.resume(conn, SimpleNamespace(actor="a"))
        peer = history(folder)
        result = auto_run.run(plan, folder, peer, timeout_seconds=20, poll_interval=0)
        expected = {"match": 3, "clean": 0, "resume": 4}
        require(result["status"] == "completed" and len(peer.sent) == expected[case]
                and all(r["owner"] != r["reviewer"] for r in result["routes"]), "Bad resolved checkpoint")
    elif case == "ready":
        runner = auto_run.Run(plan, folder, Team(), 20, 2, 0)
        runner.setup()
        runner.ensure_peers()
        runner.seed_tasks()
        runner.schedule()
    else:
        peer = Late()
        result = auto_run.run(plan, folder, peer, timeout_seconds=20, poll_interval=0)
        require(not peer.sent and result["status"] == "transport_error",
                f"{source.parent.name} {case} stale actions={len(peer.sent)}, result={result['message']}")
        with auto_run.transaction(db, write=False) as conn:
            require([tuple(r) for r in conn.execute("SELECT state,sends FROM dispatches")] == [("ready", 0)] * 2,
                    "Stale intent committed")


def invoke(source, folder, case, upgrade=None):
    from check_upgrade import isolated_environment
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", Path(__file__).resolve(), "--probe", source, case,
         upgrade or source],
        cwd=folder, env=isolated_environment(folder), stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
    expected = 73 if case.startswith("crash-") else 0
    require(result.returncode == expected, f"{case} failed: {result.stderr[-1200:]!r}")


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "--probe":
        probe(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
        return
    from check_upgrade import EDITIONS, release
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="Use local candidate instead of rebuilt ZIPs")
    options = parser.parse_args()
    with TemporaryDirectory(prefix="guard-") as tmp:
        base = Path(tmp).resolve()
        for name, _, current in EDITIONS:
            old = "v1.6.19" if name == "codex-team" else "v2.2.29"
            previous = release(ROOT / "dist" / old / (name + ".zip"), base / old, False)[0]
            new = (options.source.resolve() if options.source else
                   release(ROOT / "dist" / current / (name + ".zip"), base / current, True)[0])
            prior = "v1.6.20" if name == "codex-team" else "v2.2.30"
            middle = release(ROOT / "dist" / prior / (name + ".zip"), base / prior, False)[0]
            early = ("v1.6.14", "v1.6.15") if name == "codex-team" else ("v2.2.24", "v2.2.25")
            for tag in early:
                legacy = release(ROOT / "dist" / tag / (name + ".zip"), base / tag, False)[0]
                folder = base / (tag + "-interrupt")
                folder.mkdir()
                invoke(new, folder, "ambiguous")
                invoke(legacy, folder, "replay")
                print(name, tag, "pre-receipt replay blocked", flush=True)
            folder = base / (name + "-empty")
            folder.mkdir()
            invoke(new, folder, "ready")
            invoke(middle, folder, "legacy-empty")
            invoke(new, folder, "ambiguous-history")
            print(name, "ambiguous empty legacy ACK blocked", flush=True)
            for mode in ("fresh", "open", "adopt", "cascade", "crash-ack", "crash-verify", "crash-buffer"):
                folder = base / (name + "-" + mode)
                folder.mkdir()
                if mode == "fresh":
                    invoke(new, folder, "lost")
                elif mode.startswith("crash-"):
                    invoke(new, folder, "lost")
                    before, receipt = held(folder)
                    require(receipt == (None, None), "Expected unknown ACK")
                    invoke(new, folder, mode)
                    after, receipt = held(folder)
                    require(after == before, "Failed writer released hold or changed disputed evidence")
                    phase = "verified" if mode == "crash-buffer" else "started"
                    boundary = (None, None) if mode == "crash-ack" else ("expected-" + before[3], phase)
                    require(receipt == boundary, "Did not recover at the expected independent commit")
                elif mode == "open":
                    invoke(previous, folder, "open", new)
                elif mode == "adopt":
                    invoke(middle, folder, "lost")
                    invoke(new, folder, "wrong")
                else:
                    invoke(new, folder, "ready")
                    invoke(middle, folder, "lost")
                for version in (previous, middle, new):
                    invoke(version, folder, "wrong")
                invoke(new, folder, "match")
                for version in (previous, middle):
                    invoke(version, folder, "clean")
                print(name, mode, "foreign history blocked, reviewed recovery and clean rollback passed", flush=True)
            for version in (previous, middle):
                for case in ("pause", "expire", "claim", "rotate", "inputs"):
                    folder = base / (version.parent.name + "-" + case)
                    folder.mkdir()
                    invoke(new, folder, "ready")
                    invoke(version, folder, case)
                    if case != "claim":
                        invoke(new if case == "rotate" else version, folder, "resume")
                        invoke(new, folder, "clean")
                    print(name, version.parent.name, case, "blocked", flush=True)


if __name__ == "__main__":
    main()
