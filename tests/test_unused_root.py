"""Host evidence required before cleanup of an unused Desktop test root."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import test_session_store as store


class UnusedRoot(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(__file__).resolve().parent
        self.root = str(uuid4())
        self.title = f"[CT:{self.root}] test"
        self.thread = dict(id=self.root, cwd=str(self.workspace), name=self.title,
                           parentThreadId=None, status={"type": "notLoaded"}, turns=[])
        self.page = dict(data=[], nextCursor=None)

    def check_host(self, thread, page, *, allowed=False):
        with patch("peer_rpc.PeerRPC") as factory, patch("subprocess.Popen") as launch:
            rpc = factory.return_value
            rpc.__enter__.return_value = rpc
            replies = {"thread/read": {"thread": thread}, "thread/turns/list": page}
            rpc._request.side_effect = lambda method, params, *a, **kw: replies[method]
            args = ("fake-codex", self.workspace, self.root, self.title)
            if allowed:
                self.assertIsNone(store._confirm_unused(*args))
            else:
                with self.assertRaises(store.Hold):
                    store._confirm_unused(*args)
            launch.assert_not_called()
            rpc.start_root.assert_not_called()
            rpc.resume_root.assert_not_called()
            methods = []
            for call in rpc._request.call_args_list:
                method, params = call.args[:2]
                methods.append(method)
                self.assertIn(method, replies)
                if method == "thread/read":
                    self.assertEqual(params, {"threadId": self.root, "includeTurns": True})
                    self.assertIs(params["includeTurns"], True)
                else:
                    self.assertEqual(set(params), {"threadId", "limit"})
                    self.assertEqual(params["threadId"], self.root)
                    self.assertIs(type(params["limit"]), int)
                    self.assertGreater(params["limit"], 0)
            if allowed:
                self.assertCountEqual(methods, replies.keys())

    def test_both_queries_confirm_unused_root(self):
        self.check_host(self.thread, self.page, allowed=True)

    def test_conflicting_evidence_holds(self):
        for key, value in dict(id=str(uuid4()), cwd=str(self.workspace.parent),
                               name=self.title + " other", parentThreadId=str(uuid4()),
                               status={"type": "active"}, turns=[{"id": "turn"}]).items():
            with self.subTest(field=key):
                self.check_host({**self.thread, key: value}, self.page)
        with self.subTest(field="wrong root tag"):
            self.check_host({**self.thread, "name": f"[CT:{uuid4()}] test"}, self.page)
        for change in ({"data": [{"id": "turn"}]}, {"nextCursor": "more"},
                       {"nextCursor": ""}, {"data": None}):
            with self.subTest(change=change):
                self.check_host(self.thread, {**self.page, **change})

    def test_missing_evidence_holds(self):
        for record in (self.thread, self.page):
            for key in record:
                with self.subTest(missing=key):
                    thread, page = self.thread.copy(), self.page.copy()
                    del (thread if record is self.thread else page)[key]
                    self.check_host(thread, page)
        for change in ({"status": {}}, {"turns": None}):
            with self.subTest(change=change):
                self.check_host({**self.thread, **change}, self.page)
