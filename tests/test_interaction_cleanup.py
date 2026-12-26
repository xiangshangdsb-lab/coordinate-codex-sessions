import errno
import json
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
from threading import Event, Thread, current_thread
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import peer_interaction
from peer_rpc import PeerRPC, PeerRPCError


class InteractionCleanup(unittest.TestCase):
    def test_request_removed_during_open_keeps_live_sibling_visible(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            message = {"method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
            with closing(peer_interaction.RequestOwner(directory)) as owner:
                other = peer_interaction.publish_request(directory, message, owner=owner)
                with closing(peer_interaction.RequestOwner(directory)) as abandoned:
                    ticket = peer_interaction.publish_request(directory, message, owner=abandoned)
                target = directory / f"{ticket}.request.json"
                open_file = Path.open

                def removed_before_open(path, *args, **kwargs):
                    if path == target:
                        peer_interaction.retire(directory, ticket)
                        raise PermissionError(errno.EACCES, "Permission denied", str(path))
                    return open_file(path, *args, **kwargs)

                with patch.object(Path, "open", new=removed_before_open):
                    self.assertEqual([request["id"] for request in peer_interaction.pending_requests(directory)], [other])
                with self.assertRaises(FileNotFoundError):
                    peer_interaction.respond(directory, ticket, {"decision": "accept"})
                self.assertFalse((directory / f"{ticket}.response.json").exists())
                peer_interaction.respond(directory, other, {"decision": "decline"})
                self.assertEqual(peer_interaction.get_response(directory, other, message), {"decision": "decline"})

    def test_response_removed_during_open_is_absent(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            message = {"method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
            ticket = peer_interaction.publish_request(directory, message)
            peer_interaction.respond(directory, ticket, {"decision": "decline"})
            target = directory / f"{ticket}.response.json"
            open_file = Path.open

            def removed_before_open(path, *args, **kwargs):
                if path == target:
                    peer_interaction.retire(directory, ticket)
                    raise PermissionError(errno.EACCES, "Permission denied", str(path))
                return open_file(path, *args, **kwargs)

            with patch.object(Path, "open", new=removed_before_open):
                self.assertIsNone(peer_interaction.get_response(directory, ticket, message))
            self.assertEqual(peer_interaction.pending_requests(directory), [])

    def test_unreadable_interaction_preserves_original_permission_error(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            message = {"method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
            ticket = peer_interaction.publish_request(directory, message)
            peer_interaction.respond(directory, ticket, {"decision": "decline"})
            open_file, stat_file = Path.open, Path.stat
            for kind in ("request", "response"):
                target = directory / f"{ticket}.{kind}.json"
                denied = PermissionError(errno.EACCES, "Original access denial", str(target))
                for metadata_error in (None, PermissionError(errno.EACCES, "Cannot inspect metadata"),
                                       OSError(errno.EIO, "Metadata unavailable")):
                    with self.subTest(kind=kind, metadata_error=metadata_error):
                        def denied_open(path, *args, **kwargs):
                            if path == target:
                                raise denied
                            return open_file(path, *args, **kwargs)

                        def inspect_path(path, *args, **kwargs):
                            if path == target and metadata_error is not None:
                                raise metadata_error
                            return stat_file(path, *args, **kwargs)

                        with patch.object(Path, "open", new=denied_open), \
                                patch.object(Path, "stat", new=inspect_path), \
                                self.assertRaises(PermissionError) as caught:
                            if kind == "request":
                                peer_interaction.pending_requests(directory)
                            else:
                                peer_interaction.get_response(directory, ticket, message)
                        self.assertIs(caught.exception, denied)

    def test_concurrent_status_probes_cannot_revive_a_dead_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with closing(peer_interaction.RequestOwner(directory)) as owner:
                ticket = peer_interaction.publish_request(directory, {
                    "method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"},
                }, owner=owner)
            acquired, release = Event(), Event()
            observations = []
            lock = peer_interaction._lock_owner

            def hold_probe(stream, *args, **kwargs):
                result = lock(stream, *args, **kwargs)
                if current_thread() is reader:
                    acquired.set()
                    if not release.wait(timeout=3):
                        raise TimeoutError("The regression did not release the status probe")
                return result

            def inspect():
                observations.append(peer_interaction.pending_requests(directory))

            reader = Thread(target=inspect, daemon=True)
            with patch("peer_interaction._lock_owner", side_effect=hold_probe):
                reader.start()
                try:
                    self.assertTrue(acquired.wait(timeout=1))
                    with self.subTest(operation="list"):
                        self.assertEqual(peer_interaction.pending_requests(directory), [])
                    with self.subTest(operation="respond"):
                        with self.assertRaisesRegex(ValueError, "no longer active"):
                            peer_interaction.respond(directory, ticket, {"decision": "accept"})
                        self.assertFalse((directory / f"{ticket}.response.json").exists())
                finally:
                    release.set()
                    reader.join(timeout=1)
            self.assertFalse(reader.is_alive())
            self.assertEqual(observations, [[]])

    def test_live_owners_and_legacy_requests_remain_independent(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            message = {"method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
            with closing(peer_interaction.RequestOwner(directory)) as first, \
                    closing(peer_interaction.RequestOwner(directory)) as second:
                old = peer_interaction.publish_request(directory, message)
                one = peer_interaction.publish_request(directory, message, owner=first)
                two = peer_interaction.publish_request(directory, message, owner=second)
                pending = peer_interaction.pending_requests(directory)
                self.assertEqual({record["id"] for record in pending}, {old, one, two})
                self.assertTrue(all(set(record) == {"id", "method", "params"} for record in pending))
                first.close()
                self.assertEqual({record["id"] for record in peer_interaction.pending_requests(directory)}, {old, two})
                with self.assertRaisesRegex(ValueError, "no longer active"):
                    peer_interaction.respond(directory, one, {"decision": "accept"})
                for ticket in (old, two):
                    peer_interaction.respond(directory, ticket, {"decision": "decline"})
                    self.assertEqual(peer_interaction.get_response(directory, ticket, message), {"decision": "decline"})
                self.assertEqual(peer_interaction.pending_requests(directory), [])

    def test_owner_closing_during_response_publication_withdraws_the_answer(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with closing(peer_interaction.RequestOwner(directory)) as owner:
                ticket = peer_interaction.publish_request(directory, {
                    "method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"},
                }, owner=owner)
                link = peer_interaction.os.link

                def close_after_link(source, destination):
                    link(source, destination)
                    owner.close()

                with patch("peer_interaction.os.link", side_effect=close_after_link):
                    with self.assertRaisesRegex(ValueError, "no longer active"):
                        peer_interaction.respond(directory, ticket, {"decision": "accept"})
                self.assertFalse((directory / f"{ticket}.response.json").exists())
                self.assertEqual(peer_interaction.pending_requests(directory), [])

    def test_slow_owner_creation_cannot_reactivate_a_closed_transport(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with closing(peer_interaction.RequestOwner(directory)) as owner:
                opening, release = Event(), Event()
                errors = []
                open_file = peer_interaction.os.open

                def delayed_open(*args, **kwargs):
                    opening.set()
                    if not release.wait(timeout=3):
                        raise TimeoutError("The regression did not release the owner file")
                    return open_file(*args, **kwargs)

                def publish():
                    try:
                        peer_interaction.publish_request(directory, {
                            "method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"},
                        }, owner=owner)
                    except Exception as error:
                        errors.append(error)

                with patch("peer_interaction.os.open", side_effect=delayed_open):
                    worker = Thread(target=publish, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(opening.wait(timeout=1))
                        started = time.monotonic()
                        owner.close()
                        self.assertLess(time.monotonic() - started, 0.5)
                    finally:
                        release.set()
                        worker.join(timeout=1)
                self.assertFalse(worker.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], ValueError)
                self.assertIn("no longer active", str(errors[0]))
                self.assertEqual(peer_interaction.pending_requests(directory), [])
                self.assertEqual(list(directory.glob("*.request.json")), [])

    def test_reused_rpc_id_after_close_needs_a_new_owned_decision(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder) / "interactions"
            rpc = PeerRPC(Path(folder), codex=sys.executable, team_members=True,
                          register_v1_roots=False, interaction_dir=directory)
            rpc._send = Mock()
            request = {"id": "approval", "method": peer_interaction.FILE_CHANGE, "params": {"itemId": "patch"}}
            try:
                for epoch in (0, 1):
                    rpc.process = Mock()
                    rpc.process.poll.return_value = 0
                    rpc.messages.put(request)
                    rpc._receive(time.monotonic() + 2)
                    current, = peer_interaction.pending_requests(directory)
                    if epoch == 0:
                        first = current["id"]
                        rpc.close()
                    else:
                        self.assertNotEqual(current["id"], first)
                        with self.assertRaises((FileNotFoundError, ValueError)):
                            peer_interaction.respond(directory, first, {"decision": "accept"})
                        peer_interaction.respond(directory, current["id"], {"decision": "decline"})
                        rpc.messages.put({"method": "serverRequest/resolved", "params": {"requestId": "other"}})
                        rpc._receive(time.monotonic() + 2)
                        self.assertEqual(rpc._send.call_args.args[0], {"id": "approval", "result": {"decision": "decline"}})
                        self.assertEqual(peer_interaction.pending_requests(directory), [])
            finally:
                rpc.close()

    def test_process_exit_after_link_cannot_leave_a_live_approval(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder) / "interactions"
            other = peer_interaction.publish_request(directory, {
                "method": peer_interaction.USER_INPUT, "params": {"questions": []},
            })
            program = textwrap.dedent("""\
                import os
                from pathlib import Path
                import sys
                from threading import Event
                from unittest.mock import Mock, patch
                sys.path.insert(0, sys.argv[1])
                import peer_interaction
                from peer_rpc import PeerRPC, PeerRPCError
                directory = Path(sys.argv[2])
                rpc = PeerRPC(directory, codex=sys.executable, team_members=True,
                              register_v1_roots=False, interaction_dir=directory / "interactions")
                rpc.roots.add("root")
                closed, linked = Event(), Event()
                process = rpc.process = Mock()
                process.stdin.close.side_effect = closed.set
                process.kill.side_effect = closed.set
                process.wait.side_effect = lambda timeout=None: closed.wait(timeout=timeout)
                process.poll.side_effect = lambda: 0 if closed.is_set() else None
                rpc.messages.put({"id": 1, "result": {"turn": {"id": "turn"}}})
                rpc.messages.put({"id": "approval", "method": peer_interaction.FILE_CHANGE,
                                  "params": {"threadId": "root", "turnId": "turn", "itemId": "patch"}})
                link = peer_interaction.os.link
                def hold_link(source, destination):
                    link(source, destination)
                    linked.set()
                    if sys.argv[3] == "abrupt":
                        os._exit(0)  # No close or finalizers: only the OS releases the owner lock.
                    Event().wait(30)
                with patch("peer_interaction.os.link", side_effect=hold_link):
                    try:
                        rpc.run_turns({"root": "ask"}, timeout=0.25)
                    except PeerRPCError:
                        os._exit(0 if linked.is_set() and closed.is_set() else 2)
                os._exit(3)
                """)
            for mode in ("timeout", "abrupt"):
                before = set(directory.glob("*.request.json"))
                result = subprocess.run([sys.executable, "-B", "-c", program,
                                         str(Path(__file__).resolve().parents[1] / "scripts"), folder, mode],
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                path, = set(directory.glob("*.request.json")) - before
                orphan = path.stem.removesuffix(".request")
                # Windows may finish releasing a dead process's locks shortly
                # after wait returns. No Python cleanup can run in this child.
                until = time.monotonic() + 1
                while True:
                    pending = peer_interaction.pending_requests(directory)
                    if [request["id"] for request in pending] == [other] or time.monotonic() >= until:
                        break
                    time.sleep(0.01)
                with self.subTest(mode=mode, operation="list"):
                    self.assertEqual([request["id"] for request in pending], [other])
                with self.subTest(mode=mode, operation="respond"):
                    with self.assertRaisesRegex(ValueError, "no longer active"):
                        peer_interaction.respond(directory, orphan, {"decision": "accept"})
                    self.assertFalse((directory / f"{orphan}.response.json").exists())

    def test_timed_out_publication_cannot_leave_an_unanswerable_request(self):
        for delayed in ("before publication", "after publication"):
            with self.subTest(delayed=delayed), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                directory = root / "interactions"
                other = peer_interaction.publish_request(directory, {
                    "method": peer_interaction.USER_INPUT, "params": {"questions": []},
                })
                rpc = PeerRPC(root, codex=sys.executable, team_members=True,
                              register_v1_roots=False, interaction_dir=directory)
                rpc.roots.update(("finished", "waiting"))
                stalled, release, settled, closed = (Event() for _ in range(4))

                def send(line):
                    message = json.loads(line)
                    if message["method"] != "turn/start":
                        return
                    thread = message["params"]["threadId"]
                    turn_id = thread + "-turn"
                    rpc.messages.put({"id": message["id"], "result": {"turn": {"id": turn_id}}})
                    if thread == "finished":
                        rpc.messages.put({"method": "turn/completed", "params": {
                            "threadId": thread, "turn": {"id": turn_id, "status": "completed",
                            "items": [{"type": "agentMessage", "phase": "final_answer", "text": "keep me"}]},
                        }})
                    else:
                        rpc.messages.put({"id": "approval", "method": peer_interaction.FILE_CHANGE,
                                          "params": {"threadId": thread, "turnId": turn_id, "itemId": "patch"}})

                process = rpc.process = Mock()
                process.stdin.write.side_effect = send
                process.stdin.close.side_effect = closed.set
                process.kill.side_effect = closed.set
                process.wait.side_effect = lambda timeout=None: closed.wait(timeout=timeout)
                process.poll.side_effect = lambda: 0 if closed.is_set() else None
                link = peer_interaction.os.link
                publish_request = peer_interaction.publish_request

                def finish_publication(*args, **kwargs):
                    try:
                        return publish_request(*args, **kwargs)
                    finally:
                        settled.set()

                def delayed_link(source, destination):
                    if delayed == "after publication":
                        link(source, destination)
                    stalled.set()
                    if not release.wait(timeout=3):
                        raise TimeoutError("The regression did not release the filesystem write")
                    if delayed == "before publication":
                        link(source, destination)

                try:
                    started = time.monotonic()
                    with patch("peer_interaction.os.link", side_effect=delayed_link), \
                            patch("peer_interaction.publish_request", side_effect=finish_publication):
                        try:
                            with self.assertRaisesRegex(PeerRPCError, "deadline expired") as caught:
                                rpc.run_turns({"finished": "finish", "waiting": "ask"}, timeout=0.25)
                            self.assertTrue(stalled.is_set(), "The interaction never reached the filesystem")
                            self.assertTrue(closed.is_set(), "The timed out owner was left running")
                            self.assertLess(time.monotonic() - started, 1.0)
                            self.assertEqual(caught.exception.completed_replies, {"finished": "keep me"})
                            # A closed owner is already inactive while publication
                            # is blocked, even if its request is visible on disk.
                            requests = peer_interaction.pending_requests(directory)
                            self.assertEqual([request["id"] for request in requests], [other])
                            if delayed == "after publication":
                                orphan, = set(directory.glob("*.request.json")) - {directory / f"{other}.request.json"}
                                with self.assertRaisesRegex(ValueError, "no longer active"):
                                    peer_interaction.respond(directory, orphan.stem.removesuffix(".request"),
                                                             {"decision": "accept"})
                        finally:
                            release.set()
                            if stalled.is_set():
                                self.assertTrue(settled.wait(timeout=1), "The publisher did not finish cleanup")
                        # The final state follows publish_request's entire finally,
                        # not just the link, while the deadline was checked above.
                        requests = peer_interaction.pending_requests(directory)
                        self.assertEqual([request["id"] for request in requests], [other])
                        self.assertEqual(list(directory.glob("*.request.json")), [directory / f"{other}.request.json"])
                        self.assertEqual(list(directory.glob("*.response.json")), [])
                finally:
                    release.set()
                    rpc.close()


if __name__ == "__main__":
    unittest.main()
