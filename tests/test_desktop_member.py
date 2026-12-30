"""Exercise Desktop handoff with protocol-shaped history and real permission records."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from peer_files import bind_workspace
from peer_permissions import PermissionGrant
from peer_rpc import PeerRPCError
from worker_models import V1_PRESETS, resolve

PROFILE = {"model": "gpt-6.3-astra", "effort": "low"}
JOB = {"goal": "Read <one> & verify A+B", "title": "Inspection",
       "tools": ["iab", "artifact_session"], "profile": PROFILE}
OWNER, ROOT_ID, WARM, TURN, MIDDLE, LEAF = (str(uuid4()) for _ in range(6))
APP = "codex-app-tools@openai-bundled"
NAMES = ["send_message_to_thread", "read_thread", "wait_threads", "navigate_to_codex_page"]


def agent(text):
    return {"type": "agentMessage", "phase": "final_answer", "text": text}


def call(server, name="js", status="completed"):
    return {"type": "mcpToolCall", "server": server, "tool": name, "status": status,
            "arguments": {"secret": "do-not-copy"}, "result": {"content": [{"type": "text", "text": ("# Selected Browser\n- Type: iab\nBrowser tab: 1, Title: test" if server == "cua_repl" else "private")}]}}


class Driver:
    def __init__(self, home):
        self.cwd = home / "work"
        self.cwd.mkdir()
        self.workspace = bind_workspace(self.cwd)
        self.home = home
        self.host_permissions = PermissionGrant(":danger-full-access", "danger-full-access",
                                               {"type": "dangerFullAccess"}, "never", "user",
                                               "coordinator_turn", [])
        self.calls, self.profiles, self.permissions, self.rollout_paths = [], {}, {}, {}
        self.threads, self.pages = {}, {}
        self.config = {"plugins": {APP: {"enabled": True}}}
        self.prime = True
        self.team_members = self.inherit_permissions = True
        self.host_mode = None
        self.deadline = 1e20

    def _bounded_io(self, fn, *_args, **_kwargs):
        return fn()

    def _permissions(self, *_args, **_kwargs):
        from peer_permissions import desktop_tool_config
        return {"config": desktop_tool_config(self.host_permissions, self._request, self.cwd)}

    def _request(self, method, params, *args, **kwargs):
        self.calls.append(method)
        if method == "config/read":
            return {"config": self.config}
        if method == "thread/read":
            return {"thread": deepcopy(self.threads[params["threadId"]])}
        if method == "thread/turns/list":
            return deepcopy(self.pages[params["threadId"]])
        raise AssertionError(method)

    def node(self, uid, parent, turn_id, items):
        p = self.home / "sessions" / (uid + ".jsonl")
        self.threads[uid] = {"id": uid, "sessionId": uid, "parentThreadId": parent, "cwd": str(self.cwd),
                             "path": str(p), "ephemeral": False, "originator": "Codex Desktop"}
        page = self.pages.setdefault(uid, {"data": [], "nextCursor": None})
        page["data"].insert(0, {"id": turn_id, "status": "completed", "completedAt": 41, "items": items})
        self.rollout_paths[uid] = str(p)
        self.context(uid)

    def context(self, uid, **delta):
        path = Path(self.rollout_paths[uid])
        path.parent.mkdir(exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            print(json.dumps({"type": "session_meta", "payload": {"id": uid}}), file=f)
            for i, turn in enumerate(self.pages[uid]["data"]):
                payload = dict(PROFILE, sandbox_policy={"type": "danger-full-access"},
                               active_permission_profile={"id": ":danger-full-access"}, approval_policy="never",
                               approvals_reviewer="user", disabled_plugin_ids=[], turn_id=turn["id"])
                if not i:
                    payload.update(delta)
                print(json.dumps({"type": "turn_context", "payload": payload}), file=f)

    def start_root(self, profile=None, title=None):
        self.calls.append("start")
        self.profiles[ROOT_ID] = resolve(profile, presets=V1_PRESETS)
        self.permissions[ROOT_ID] = {}
        return ROOT_ID

    def run_turns(self, prompts, timeout, *args, **kwargs):
        self.calls.append("prime")
        if set(prompts) != {ROOT_ID} or JOB["goal"] in prompts[ROOT_ID] or timeout <= 0:
            raise AssertionError("business prompt in setup or invalid timeout")
        if self.prime:
            self.permissions[ROOT_ID]["last_verified_turn_id"] = WARM
        self.node(ROOT_ID, None, WARM, [agent("READY")])
        return {ROOT_ID: "READY"}


class DesktopTests(unittest.TestCase):
    def setUp(self):
        import desktop_member as desktop
        self.desktop = desktop
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.rpc = Driver(home)
        env = patch.dict(os.environ, CODEX_HOME=str(home), CODEX_THREAD_ID=OWNER,
                         CODEX_INTERNAL_ORIGINATOR_OVERRIDE="Codex Desktop", CODEX_APP_TOOLS_PIPE_PATH="test",
                         CODEX_TEAM_PARENT_TOOLS=json.dumps(["mcp__codex_app__" + name for name in NAMES]))
        env.start()
        self.addCleanup(env.stop)

    def start(self):
        self.request, self.record = self.desktop.prepare(self.rpc, deepcopy(JOB), 30)
        return self.request

    def delivery(self):
        req = self.start()
        output = ("<codex_delegation>\n  <source_thread_id>" + OWNER + "</source_thread_id>\n  <input>"
                  + req["prompt"] + "</input>\n</codex_delegation>")
        delegated = dict(type="functionCallOutput", namespace="codex_app", kind="delegation",
                         name="send_message_to_thread", output=output)
        self.rpc.node(ROOT_ID, None, TURN, [delegated, call("artifact_session"), call("cua_repl"), agent("done")])
        return self.rpc.pages[ROOT_ID]["data"][0]

    def check(self, expected=TURN):
        return self.desktop.observe(self.rpc, self.record, expected)

    def prepare_first(self, *, wrong_effort=False):
        request = self.rpc._request
        self.settings = []
        self.rpc._agent_mode = "proactive"

        def handle(method, params, *args, **kwargs):
            if method == "thread/settings/update":
                self.settings.append(dict(params))
                self.rpc.threads[ROOT_ID] = {
                    "id": ROOT_ID, "sessionId": ROOT_ID, "parentThreadId": None, "ephemeral": False,
                    "cwd": str(self.rpc.cwd), "model": PROFILE["model"], "turns": [],
                    "reasoningEffort": "ultra" if wrong_effort else "low",
                }
                return {}
            return request(method, params, *args, **kwargs)

        self.rpc._request = handle
        self.request, self.record = self.desktop.prepare(self.rpc, deepcopy(JOB), 30, first_turn=True)

    def test_first_turn_persists_the_grant_without_starting_a_model_turn(self):
        self.prepare_first()
        self.assertEqual(self.settings, [dict(threadId=ROOT_ID, model=PROFILE["model"], effort="low",
                                              multiAgentMode="proactive",
                                              **self.rpc.host_permissions.parameters(turn=True))])
        self.assertNotIn("prime", self.rpc.calls)
        self.assertIsNone(self.record["bootstrap_turn_id"])
        self.assertEqual(self.record["version"], 2)
        message = {"type": "functionCallOutput", "namespace": "codex_app", "kind": "delegation",
                   "name": "send_message_to_thread", "output": (
                       "<codex_delegation>\n  <source_thread_id>" + OWNER + "</source_thread_id>\n  <input>"
                       + self.request["prompt"] + "</input>\n</codex_delegation>")}
        self.rpc.node(ROOT_ID, None, TURN, [message, call("cua_repl"), call("artifact_session"), agent("done")])
        self.assertEqual(self.check()["status"], "received")
        self.rpc.context(ROOT_ID, approval_policy="on-request")
        with self.assertRaises(ValueError):
            self.check()

    def test_first_turn_rejects_unconfirmed_settings_without_paid_fallback(self):
        with self.assertRaises(ValueError):
            self.prepare_first(wrong_effort=True)
        self.assertNotIn("prime", self.rpc.calls)

    def test_no_missing_bootstrap_for_existing_receipts(self):
        self.delivery()
        self.record["bootstrap_turn_id"] = None
        with self.assertRaises(ValueError):
            self.check()

    def test_first_turn_cannot_reinterpret_a_two_turn_history(self):
        self.delivery()
        self.record.update(version=2, bootstrap_turn_id=None)
        with self.assertRaises(ValueError):
            self.check()

    def completion(self, *, position=None, conflict=False, newer=False, fail=False):
        self.delivery()
        request = self.rpc._request
        self.updates = []
        state = {"revision": "observed", "firstUnread": position or {"type": "turn", "turnId": TURN}}

        def serve(method, params, *args, **kwargs):
            if method == "thread/readState/update":
                self.updates.append(params)
                if conflict:
                    raise PeerRPCError("read state conflict")
                state.update(revision="ack", firstUnread=None)
                return {"readState": deepcopy(state)}
            result = request(method, params, *args, **kwargs)
            if method == "thread/read" and "includeTurns" in params:
                if fail:
                    raise PeerRPCError("unsupported")
                result["thread"]["status"] = {"type": "notLoaded"}
                result["readState"] = deepcopy(state)
            if method == "thread/turns/list" and params.get("limit") == 1:
                self.assertEqual(params["itemsView"], "notLoaded")
                result["data"] = result["data"][:1]
                if newer:
                    result["data"][0]["id"] = str(uuid4())
            return result

        self.rpc._request = serve
        self.receipt = self.rpc.home / "attempt.json"
        self.record["run_identity"] = self.desktop.identity(self.receipt.parent.stat())
        return lambda: self.desktop.finish(self.rpc, self.record, TURN, self.receipt)

    def test_desktop_finish_uses_guarded_ack_and_is_idempotent(self):
        finish = self.completion()
        self.assertEqual(self.check()["status"], "received")
        self.assertFalse(self.updates)
        result = finish()
        self.assertEqual(result["status"], "received")
        self.assertEqual(result["member_read_state"], "read")
        self.assertEqual(finish()["member_read_state"], "read")
        self.assertEqual(self.updates, [{"threadId": ROOT_ID, "expectedRevision": "observed",
                                         "operation": {"type": "read"}}])

    def test_finish_refuses_a_mismatched_or_failed_old_warmup(self):
        finish = self.completion()
        self.rpc.pages[ROOT_ID]["data"][1]["items"] = [agent("NOT READY")]
        with self.assertRaises(ValueError):
            finish()
        self.assertFalse(self.updates)

    def test_finish_requires_explicit_read_proof(self):
        finish = self.completion()
        serve = self.rpc._request

        def incomplete(method, params, **kwargs):
            data = serve(method, params, **kwargs)
            if "readState" in data:
                data["readState"].pop("firstUnread")
            return data

        self.rpc._request = incomplete
        self.assertEqual(finish()["member_read_state"], "unconfirmed")
        self.assertFalse(self.updates)

    def test_desktop_finish_preserves_manual_unread_and_foreign_results(self):
        home = self.rpc.home
        for args in (dict(position={"type": "threadStart"}), dict(position={"type": "turn", "turnId": WARM}),
                     dict(newer=True), dict(fail=True)):
            with self.subTest(args=args):
                # Use a fresh driver for every history.
                self.rpc = Driver(Path(tempfile.mkdtemp(dir=home)))
                with patch.dict(os.environ, CODEX_HOME=str(self.rpc.home)):
                    result = self.completion(**args)()
                self.assertEqual(result["status"], "received")
                self.assertEqual(result["member_read_state"], "unconfirmed")
                self.assertFalse(self.updates)

    def test_finish_does_not_write_a_marker_in_a_replaced_run_directory(self):
        finish = self.completion()
        self.record["run_identity"] = [-1, -1]
        self.assertEqual(finish()["member_read_state"], "unconfirmed")
        self.assertFalse(self.receipt.exists())
        self.assertFalse(self.updates)

    def test_finish_rejects_an_ack_without_an_explicit_read_position(self):
        finish = self.completion()
        serve = self.rpc._request
        def incomplete(method, params, **kwargs):
            data = serve(method, params, **kwargs)
            if method == "thread/readState/update":
                data["readState"].pop("firstUnread")
            return data

        self.rpc._request = incomplete
        self.assertEqual(finish()["member_read_state"], "unconfirmed")
        self.assertEqual(len(self.updates), 1)

    def test_desktop_finish_does_not_retry_after_conflict(self):
        finish = self.completion(conflict=True)
        for _ in range(2):
            self.assertEqual(finish()["member_read_state"], "unconfirmed")
        self.assertEqual(len(self.updates), 1)

    def test_desktop_finish_opt_out_keeps_normal_delivery(self):
        finish = self.completion()
        with patch.dict(os.environ, CODEX_TEAM_KEEP_NOTIFICATIONS="1"):
            self.assertEqual(finish()["member_read_state"], "preserved")
        self.assertFalse(self.updates)

    def test_desktop_finish_never_confirms_missing_evidence(self):
        finish = self.completion()
        self.rpc.pages[ROOT_ID]["data"][0]["items"] = self.rpc.pages[ROOT_ID]["data"][0]["items"][:1]
        result = finish()
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(self.updates)

    def test_ready_after_verified_warmup_and_profile_preserved(self):
        req = self.start()
        self.assertEqual(req["threadId"], ROOT_ID)
        self.assertEqual((req["hostId"], req["model"], req["thinking"]), ("local", PROFILE["model"], "low"))
        self.assertEqual([c for c in self.rpc.calls if c in ("prime", "start")], ["start", "prime"])
        self.assertNotIn(JOB["goal"], json.dumps(self.record))
        self.assertEqual(self.check(None)["status"], "pending")
        self.assertEqual(self.rpc.calls.count("start"), 1)

    def test_no_verified_warmup_no_request(self):
        self.rpc.prime = False
        with self.assertRaises((ValueError, PeerRPCError)):
            self.start()

    def test_no_desktop_or_disallowed_tools_no_worker(self):
        for name in ("CODEX_TEAM_PARENT_TOOLS", "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE"):
            with self.subTest(name=name), patch.dict(os.environ, {name: ""}):
                with self.assertRaises(ValueError):
                    self.start()
        self.rpc.config["plugins"][APP]["mcp_servers"] = {"codex_app": {"disabled_tools": ["navigate_to_codex_page"]}}
        with self.assertRaises(ValueError):
            self.start()
        self.assertNotIn("start", self.rpc.calls)

    def test_foreign_targets_and_tools_invalid_before_start(self):
        for key, value in [("thread_id", LEAF), ("tools", []), ("tools", ["chrome"]), ("tools", ["iab", "iab"]),
                           ("model", "gpt-6.3-astra"), ("profile", {"effort": ""}), ("goal", " ")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.desktop.prepare(self.rpc, {**JOB, key: value}, 30)
        self.assertNotIn("start", self.rpc.calls)

    def test_lost_ack_recovered_without_dispatch_or_arg_copy(self):
        self.delivery()
        result = self.check(None)
        self.assertEqual(result["status"], "received")
        self.assertEqual(result["turn_id"], TURN)
        self.assertEqual(result["answer"], "done")
        self.assertNotIn("do-not-copy", json.dumps(result))
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result, self.check())
        self.assertEqual(self.rpc.calls.count("prime"), 1)

    def test_refuse_mismatched_identity_or_sender_and_ambiguous_history(self):
        t = self.delivery()
        with self.assertRaises(ValueError):
            self.check(WARM)
        for k, v in [("id", LEAF), ("cwd", str(self.rpc.home)), ("ephemeral", True), ("parentThreadId", OWNER)]:
            with patch.dict(self.rpc.threads[ROOT_ID], {k: v}), self.assertRaises(ValueError):
                self.check()
        source = t["items"][0]
        for k, v in [("namespace", "other"), ("name", "other"), ("kind", "other"),
                     ("output", source["output"].replace(OWNER, LEAF)), ("output", source["output"] + "more")]:
            with patch.dict(source, {k: v}), self.assertRaises(ValueError):
                self.check()
        for bad in ({"nextCursor": "more"}, {"data": [t, t]}, {"data": [t]}):
            with patch.dict(self.rpc.pages[ROOT_ID], bad), self.assertRaises(ValueError):
                self.check()

    def test_not_loaded_while_desktop_active_does_not_mean_failure(self):
        t = self.delivery()
        t.update(status="interrupted", completedAt=None)
        self.assertEqual(self.check()["status"], "pending")
        t.update(status="failed", completedAt=123)
        self.assertEqual(self.check()["status"], "failed")
        self.assertEqual(self.rpc.calls.count("start"), 1)

    def test_model_permissions_and_plugins_must_match(self):
        self.delivery()
        for change in [dict(effort="high"), dict(model="other"), dict(sandbox_policy={"type": "read-only"}),
                       dict(disabled_plugin_ids=["browser"]), dict(approval_policy="on-request"),
                       dict(active_permission_profile=None), dict(approvals_reviewer="auto_review")]:
            with self.subTest(change=change), self.assertRaises((ValueError, PeerRPCError)):
                self.rpc.context(ROOT_ID, **change)
                self.check()

    def test_no_tool_credit_from_failures_mentions_or_helpers(self):
        t = self.delivery()
        t["items"][1]["status"] = "failed"
        t["items"].insert(1, call("artifact_session", "js_reset"))
        t["items"].insert(1, dict(agent("artifact_session.js passed"), phase="commentary"))
        self.add_child(t, MIDDLE, ROOT_ID)
        self.assertEqual(self.check()["status"], "unverified")

    def add_child(self, t, child, parent):
        t["items"].insert(1, dict(type="subAgentActivity", kind="started", agentThreadId=child))
        self.rpc.node(child, parent, str(uuid4()), [call("artifact_session"), agent("child")])
        return self.rpc.pages[child]["data"][0]

    def test_verify_descendants_and_never_accept_wrong_parent(self):
        t = self.delivery()
        middle = self.add_child(t, MIDDLE, ROOT_ID)
        leaf = self.add_child(middle, LEAF, MIDDLE)
        result = self.check()
        self.assertEqual(result["status"], "received")
        self.assertEqual(set(result["agents"]), {MIDDLE, LEAF})
        self.assertEqual(result["agents"][LEAF]["parent"], MIDDLE)
        leaf.update(status="inProgress", completedAt=None)
        self.assertEqual(self.check()["status"], "pending")
        leaf.update(status="completed", completedAt=44)
        self.rpc.context(LEAF, effort="high")
        with self.assertRaises((ValueError, PeerRPCError)):
            self.check()
        self.rpc.context(LEAF)
        self.rpc.threads[LEAF]["parentThreadId"] = ROOT_ID
        with self.assertRaises(ValueError):
            self.check()

    def test_no_iab_credit_from_plain_js_or_extension(self):
        t = self.delivery()
        index = next(i for i, x in enumerate(t["items"]) if x.get("server") == "cua_repl")
        evidence = t["items"][index]["result"]
        for text in ("", "Browser tab: 2, Title: Extension",
                     "# Selected Browser\n- Type: extension\nBrowser tab: 2, Title: Extension",
                     "# Selected Browser\n- Type: iab\n", "js kernel reset"):
            with self.subTest(text=text), patch.dict(evidence, {"content": [{"type": "text", "text": text}]}):
                self.assertEqual(self.check()["status"], "unverified")
        with patch.dict(evidence, {"isError": True}):
            self.assertEqual(self.check()["status"], "unverified")

    def test_preflight_must_verify_the_actual_model(self):
        original = self.rpc.run_turns

        def changed(*args, **kwargs):
            response = original(*args, **kwargs)
            self.rpc.context(ROOT_ID, effort="medium")
            return response

        self.rpc.run_turns = changed
        with self.assertRaisesRegex(ValueError, "model|effort"):
            self.start()

    def test_omitted_caller_or_receipt_changes_do_not_inherit_a_delivery(self):
        self.delivery()
        with patch.dict(os.environ, CODEX_THREAD_ID=LEAF), self.assertRaises(ValueError):
            self.check()
        with patch.dict(self.record, {"identity": [33, 88]}), self.assertRaises(ValueError):
            self.check()

    def test_no_approval_on_missing_or_conflicting_final(self):
        t = self.delivery()
        t["items"].append(agent("other"))
        with self.assertRaises(ValueError):
            self.check()
        t["items"] = t["items"][:-2]
        self.assertEqual(self.check()["status"], "unverified")

    def interaction(self, owner, turn, target, *, name="send_message", namespace="collaboration",
                    recorded_turn=None, repeat=False, insert=True):
        call_id = "call_" + uuid4().hex
        if insert:
            turn["items"].insert(-1, dict(type="subAgentActivity", id=call_id, kind="interacted",
                                            agentThreadId=target))
        tid = recorded_turn or turn["id"]
        path = Path(self.rpc.rollout_paths[owner])
        rows = [
            ("event_msg", dict(type="task_started", turn_id=tid)),
            ("response_item", dict(type="function_call", namespace=namespace, name=name,
                                   call_id=call_id, arguments='{"message":"private payload"}')),
        ]
        if repeat:
            rows.append(rows[-1])
        rows.append(("event_msg", dict(type="task_complete", turn_id=tid)))
        with path.open("a", encoding="utf8") as stream:
            for kind, payload in rows:
                print(json.dumps({"type": kind, "payload": payload}), file=stream)
        return call_id

    def test_three_levels_report_during_existing_turns_without_phantom_followups(self):
        t = self.delivery()
        middle = self.add_child(t, MIDDLE, ROOT_ID)
        leaf = self.add_child(middle, LEAF, MIDDLE)
        self.interaction(MIDDLE, middle, ROOT_ID)
        self.interaction(MIDDLE, middle, LEAF)
        self.interaction(LEAF, leaf, MIDDLE)
        reply = self.check()
        self.assertEqual(reply["status"], "received")
        self.assertEqual(self.check(None), reply)
        self.assertEqual(set(reply["agents"]), {MIDDLE, LEAF})
        self.assertNotIn("private payload", json.dumps(reply))
        leaf["items"].insert(0, call("cua_repl", status="failed"))
        self.assertEqual(self.check()["status"], "unverified")

    def test_child_message_does_not_authorize_an_extra_turn(self):
        t = self.delivery()
        self.add_child(t, MIDDLE, ROOT_ID)
        self.interaction(ROOT_ID, t, MIDDLE)
        self.assertEqual(self.check()["status"], "received")
        self.rpc.node(MIDDLE, ROOT_ID, str(uuid4()), [agent("extra")])
        with self.assertRaises(ValueError):
            self.check()

    def test_message_must_match_exact_actor_turn_tool_and_direct_edge(self):
        t = self.delivery()
        child = self.add_child(t, MIDDLE, ROOT_ID)
        for changes in ({"recorded_turn": str(uuid4())}, {"name": "followup_task"},
                        {"namespace": "unrelated"}, {"repeat": True}):
            with self.subTest(changes=changes):
                self.interaction(MIDDLE, child, ROOT_ID, **changes)
                with self.assertRaises(ValueError):
                    self.check()
                child["items"].pop(-2)
        other = str(uuid4())
        self.interaction(MIDDLE, child, other)
        with self.assertRaises(ValueError):
            self.check()

    def test_only_message_events_skip_followup_and_preserve_pending(self):
        t = self.delivery()
        prev = self.add_child(t, MIDDLE, ROOT_ID)
        self.interaction(ROOT_ID, t, MIDDLE, name="followup_task")
        self.assertEqual(self.check()["status"], "pending")
        self.rpc.node(MIDDLE, ROOT_ID, str(uuid4()), [call("artifact_session"), agent("second")])
        self.assertEqual(self.check()["agents"][MIDDLE]["calls"]["artifact_session.js"], 2)
        prev["status"] = "failed"
        self.assertEqual(self.check()["status"], "failed")

    def test_child_followup_is_observed_and_early_failure_preserved(self):
        t = self.delivery()
        prev = self.add_child(t, MIDDLE, ROOT_ID)
        self.rpc.node(MIDDLE, ROOT_ID, str(uuid4()), [call("artifact_session"), agent("second")])
        t["items"].insert(2, dict(type="subAgentActivity", kind="interacted", agentThreadId=MIDDLE))
        self.assertEqual(self.check()["agents"][MIDDLE]["calls"]["artifact_session.js"], 2)
        prev["status"] = "failed"
        self.assertEqual(self.check()["status"], "failed")

    def test_unowned_followup_or_reused_native_actor_rejected(self):
        t = self.delivery()
        other = dict(type="subAgentActivity", kind="interacted", agentThreadId=MIDDLE)
        t["items"].append(other)
        with self.assertRaises(ValueError):
            self.check()
        t["items"].pop()
        self.add_child(t, MIDDLE, ROOT_ID)
        self.rpc.node(MIDDLE, ROOT_ID, str(uuid4()), [agent("unattributed")])
        with self.assertRaises(ValueError):
            self.check()

    def assert_untrusted_delivery(self):
        try:
            result = self.check()
        except ValueError:
            return
        self.assertEqual(result["status"], "unverified")

    def test_reject_user_input_during_delivery(self):
        t = self.delivery()
        t["items"].insert(2, dict(type="userMessage", content=[dict(type="text", text="Another task")]))
        self.assert_untrusted_delivery()

    def test_reject_second_desktop_delegation(self):
        t = self.delivery()
        extra = deepcopy(t["items"][0])
        extra["output"] = extra["output"].replace(OWNER, LEAF)
        t["items"].insert(2, extra)
        self.assert_untrusted_delivery()

    def paged_child(self, revision):
        t = self.delivery()
        self.add_child(t, MIDDLE, ROOT_ID)
        for i in range(3):
            t["items"].insert(2 + i, dict(type="subAgentActivity", kind="interacted", agentThreadId=MIDDLE))
            self.rpc.node(MIDDLE, ROOT_ID, str(uuid4()), [call("artifact_session"), agent("followup")])
        turns = self.rpc.pages[MIDDLE]["data"]
        original = self.rpc._request
        cursors = []

        def request(method, params, *args, **kwargs):
            if method != "thread/turns/list" or params["threadId"] != MIDDLE:
                return original(method, params, *args, **kwargs)
            cursor = params.get("cursor")
            cursors.append(cursor)
            self.assertEqual(cursors, [None, "older"][:len(cursors)])
            return dict(threadId=MIDDLE, data=deepcopy(turns[:3] if cursor is None else turns[3:]),
                        nextCursor="older" if cursor is None else None,
                        itemsRevision=7 if cursor is None else revision)

        self.rpc._request = request
        return cursors

    def test_complete_paged_child_followups(self):
        cursors = self.paged_child(7)
        result = self.check()
        self.assertEqual(cursors, [None, "older"])
        self.assertEqual(result["status"], "received")
        child = result["agents"][MIDDLE]
        self.assertEqual(child["parent"], ROOT_ID)
        self.assertEqual(child["calls"]["artifact_session.js"], 4)
        self.assertEqual(child["turn_id"], self.rpc.pages[MIDDLE]["data"][0]["id"])

    def test_reject_child_revision_change_between_pages(self):
        cursors = self.paged_child(8)
        self.assert_untrusted_delivery()
        self.assertEqual(cursors, [None, "older"])

    def followups_with_messages(self):
        root = self.delivery()
        self.add_child(root, MIDDLE, ROOT_ID)
        for i in range(3):
            root["items"].insert(2 + i, dict(type="subAgentActivity", kind="interacted", agentThreadId=MIDDLE))
            self.rpc.node(MIDDLE, ROOT_ID, str(uuid4()), [call("artifact_session"), agent("followup")])
        turns = self.rpc.pages[MIDDLE]["data"]
        for turn in reversed(turns):
            self.interaction(MIDDLE, turn, ROOT_ID)
        return Path(self.rpc.rollout_paths[MIDDLE]), turns

    def test_one_child_log_scan_per_observation_with_followups_and_messages(self):
        path, turns = self.followups_with_messages()
        opened = []
        original = Path.open

        def trace(file, *args, **kwargs):
            if file == path:
                opened.append(file)
            return original(file, *args, **kwargs)

        with patch.object(Path, "open", trace):
            for expected in (1, 2):
                result = self.check()
                self.assertEqual(result["status"], "received")
                self.assertEqual(result["agents"][MIDDLE]["calls"]["artifact_session.js"], len(turns))
                self.assertNotIn("private payload", json.dumps(result))
                self.assertEqual(len(opened), expected)

    def test_each_followup_uses_last_exact_context_without_reusing_prior_observation(self):
        path, turns = self.followups_with_messages()
        rows = path.read_text(encoding="utf8").splitlines(keepends=True)
        self.assertEqual(self.check()["status"], "received")
        for i in range(1, len(turns) + 1):
            row = json.loads(rows[i])
            row["payload"]["disabled_plugin_ids"] = ["changed"]
            bad = json.dumps(row) + "\n"
            for lines in (rows[:i] + rows[i + 1:], rows + [bad]):
                with self.subTest(turn=i), self.assertRaises((ValueError, PeerRPCError)):
                    path.write_text("".join(lines), encoding="utf8")
                    self.check()
            path.write_text("".join(rows + [bad, rows[i]]), encoding="utf8")
            self.assertEqual(self.check()["status"], "received")

    def test_multi_turn_message_must_be_unique_and_inside_its_own_completed_turn(self):
        path, turns = self.followups_with_messages()
        rows = path.read_text(encoding="utf8").splitlines(keepends=True)
        index = 1 + len(turns)
        for modified in ([rows[index + 1]] + rows[index:],
                         rows[index:index + 2] + ["broken\n"] + rows[index + 2:],
                         rows[index:index + 1] + [rows[index + 4]] + rows[index + 2:index + 4]
                         + [rows[index + 1]] + rows[index + 5:]):
            path.write_text("".join(rows[:index] + modified), encoding="utf8")
            with self.assertRaises(ValueError):
                self.check()

    def test_pending_followup_does_not_need_a_grant_yet(self):
        path, turns = self.followups_with_messages()
        rows = path.read_text(encoding="utf8").splitlines(keepends=True)
        path.write_text("".join(rows[:1] + rows[2:]), encoding="utf8")
        turns[0].update(status="inProgress", completedAt=None)
        self.assertEqual(self.check()["status"], "pending")
        turns[0].update(status="failed", completedAt=44)
        self.assertEqual(self.check()["status"], "failed")

    def test_repeated_activity_id_cannot_authorize_an_extra_descendant_turn(self):
        root = self.delivery()
        first = self.add_child(root, MIDDLE, ROOT_ID)
        self.add_child(first, LEAF, MIDDLE)
        root["items"].insert(2, dict(type="subAgentActivity", kind="interacted", agentThreadId=MIDDLE))
        self.rpc.node(MIDDLE, ROOT_ID, str(uuid4()), [agent("second")])
        key = self.interaction(MIDDLE, first, LEAF)
        second = self.rpc.pages[MIDDLE]["data"][0]
        second["items"].insert(0, dict(type="subAgentActivity", kind="interacted", id=key, agentThreadId=LEAF))
        for _ in range(2):
            self.rpc.node(LEAF, MIDDLE, str(uuid4()), [agent("extra")])
        with self.assertRaisesRegex(ValueError, "Ambiguous Desktop interaction"):
            self.check()

    def test_bad_mcp_result_or_reset_browser_is_not_a_page(self):
        t = self.delivery()
        artifact = t["items"][1]
        with patch.dict(artifact, result={}):
            self.assertEqual(self.check()["status"], "unverified")
        selected = call("cua_repl")
        selected["result"]["content"][0]["text"] = "# Selected Browser\n- Type: iab"
        tab = call("cua_repl")
        tab["result"]["content"][0]["text"] = "Browser tab: 8, Title: other"
        t["items"][2:3] = [selected, call("cua_repl", "js_reset"), tab]
        self.assertEqual(self.check()["status"], "unverified")

    def test_mcp_failure_stays_visible_alongside_an_independent_js_success(self):
        t = self.delivery()
        t["items"].insert(1, call("artifact_session", status="failed"))
        result = self.check()
        self.assertEqual(result["failures"], {"artifact_session.js": 1})
        self.assertNotIn("private", json.dumps(result))

    def test_grant_and_profile_are_checked_on_one_snapshot_per_turn(self):
        self.delivery()
        import peer_permissions
        original = peer_permissions.read_turn_context
        counts = {}

        def seen(path, uid, turn_id, **kwargs):
            key = (uid, turn_id)
            counts[key] = counts.get(key, 0) + 1
            return original(path, uid, turn_id, **kwargs)

        with patch.object(self.desktop, "read_turn_context", seen), \
                patch.object(peer_permissions, "read_turn_context", seen):
            self.assertEqual(self.check()["status"], "received")
        self.assertEqual(counts, {(ROOT_ID, WARM): 1, (ROOT_ID, TURN): 1})

    def test_ambiguous_status_flags_are_rejected_before_io(self):
        import contextlib
        import io

        args = ["--workspace", str(self.rpc.cwd), "--run-dir", str(self.rpc.home / "run")]
        for extra in (["--stat"], ["--status", "--turn-id", TURN, "--turn-id", WARM],
                      ["--status", "--workspace", "."], ["--status", "--turn-id", "not-a-uuid"]):
            with self.subTest(extra=extra), patch.object(self.desktop, "PeerRPC") as peer, \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as err:
                    self.desktop.main(args + extra)
                self.assertEqual(err.exception.code, 2)
                peer.assert_not_called()

    def test_permitted_artifact_only_without_ui_navigation(self):
        allowed = ["mcp__codex_app__" + n for n in NAMES if n != "navigate_to_codex_page"]
        with patch.dict(os.environ, CODEX_TEAM_PARENT_TOOLS=json.dumps(allowed)):
            req, record = self.desktop.prepare(self.rpc, {**JOB, "tools": ["artifact_session"]}, 30)
            self.assertEqual(record["tools"], ["artifact_session"])
            self.assertNotIn("navigate_to_codex_page", req["prompt"])

    def test_string_history_revisions_are_opaque_and_must_be_stable(self):
        cursors = self.paged_child(7)
        original = self.rpc._request

        def request(method, params, *args, **kwargs):
            page = original(method, params, *args, **kwargs)
            if "itemsRevision" in page:
                page["itemsRevision"] = "rev:abc/3="
            return page

        self.rpc._request = request
        self.assertEqual(self.check()["status"], "received")
        self.assertEqual(cursors, [None, "older"])

    def test_failed_mcp_in_child_is_visible_and_prevents_clean_receipt(self):
        t = self.delivery()
        child = self.add_child(t, MIDDLE, ROOT_ID)
        child["items"].insert(0, call("artifact_session", status="failed"))
        result = self.check()
        self.assertEqual(result["agents"][MIDDLE]["failures"]["artifact_session.js"], 1)
        self.assertEqual(result["answer"], "done")
        self.assertEqual(result["status"], "unverified")

    def test_iab_page_must_follow_the_active_selection_in_one_block(self):
        t = self.delivery()
        block = t["items"][2]["result"]["content"][0]
        iab = "# Selected Browser\n- Type: iab\n"
        extension = "# Selected Browser\n- Type: extension\n"
        tab = "Browser tab: 1\n"
        for text in (iab + extension + tab, tab + iab):
            with self.subTest(text=text), patch.dict(block, text=text):
                self.assertEqual(self.check()["status"], "unverified")
        with patch.dict(block, text=extension + iab + tab):
            self.assertEqual(self.check()["status"], "received")

    def test_repeat_selection_cannot_use_extension_as_iab(self):
        t = self.delivery()
        selected = call("cua_repl")
        selected["result"]["content"][0]["text"] = "# Selected Browser\n- Type: iab"
        tab = call("cua_repl")
        tab["result"]["content"][0]["text"] = "# Selected Browser\n- Type: extension\nBrowser tab: 1"
        t["items"][2:3] = [selected, tab]
        self.assertEqual(self.check()["status"], "unverified")

    def test_explicitly_disabled_browser_stays_disabled_even_when_app_can_navigate(self):
        app = self.rpc.config["plugins"]
        for config in ({"features": {"browser_use": False}},
                       {"features": {"in_app_browser": False}},
                       {"plugins": {**app, "unified-computer-use@openai-bundled": {"enabled": False}}},
                       {"plugins": {**app, "browser@openai-bundled": {"enabled": False}}},
                       {"mcp_servers": {"cua_repl": {"enabled": False}}}):
            with self.subTest(config=config), patch.dict(self.rpc.config, config), self.assertRaises(ValueError):
                self.start()
        self.assertNotIn("start", self.rpc.calls)

    def test_browser_disabled_on_current_turn(self):
        self.rpc.host_permissions.disabled_plugins.append("browser@openai-bundled")
        with self.assertRaises(ValueError):
            self.start()
        self.assertNotIn("start", self.rpc.calls)

    def test_preflight_requires_an_unambiguous_desktop_request(self):
        for field in ("tools", "title", "goal", "profile"):
            job = {**JOB, field: None}
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.desktop.prepare(self.rpc, job, 30)
        self.assertNotIn("start", self.rpc.calls)

    def test_browser_request_does_not_grant_an_unspecified_artifact_operation(self):
        req, record = self.desktop.prepare(self.rpc, {**JOB, "tools": ["iab"]}, 30)
        self.assertNotIn("artifact_session", req["prompt"])
        self.assertEqual(record["tools"], ["iab"])

    def test_deny_lists_win_for_artifact_and_browser_tools(self):
        app = self.rpc.config["plugins"]
        browser = {"enabled": True, "mcp_servers": {"cua_repl": {"disabled_tools": ["js"]}}}
        for blocked in ({"mcp_servers": {"artifact_session": {"disabled_tools": ["js"]}}},
                        {"mcp_servers": {"cua_repl": {"enabled_tools": ["js_reset"]}}},
                        {"plugins": {**app, "unified-computer-use@openai-bundled": browser}}):
            with self.subTest(config=blocked), patch.dict(self.rpc.config, blocked), self.assertRaises(ValueError):
                self.start()
        self.assertNotIn("start", self.rpc.calls)
