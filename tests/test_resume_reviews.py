from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import develop as work


class ResumeReviews(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / 'source'
        root.mkdir()
        self.args = ['--workspace', str(root), '--run-dir', str(root.parent / 'run')]
        self.source = root / 'a.txt'
        self.source.write_bytes(b'before')
        self.input = root / 'input.txt'
        self.input.write_bytes(b'original')
        self.plan = {'goal': 'update a', 'tasks': [
            {'id': 'a', 'goal': 'edit a', 'files': ['a.txt'], 'read_files': ['input.txt']},
            {'id': 'b', 'goal': 'check b', 'files': ['b.txt']},
        ]}
        self.roots = [str(uuid4()), str(uuid4())]
        self.history = {}
        self.lookups = []
        self.dispatches = []
        self.approval = json.dumps({'approved': True, 'reason': 'Checked candidate'})
        transport = patch.object(work, 'PeerRPC')
        self.rpc = transport.start().return_value.__enter__.return_value
        self.addCleanup(transport.stop)
        self.rpc.profiles = {}
        self.rpc.start_root.side_effect = self.roots
        self.rpc.resume_root.side_effect = lambda thread_id, profile=None: thread_id
        self.rpc.find_turn.side_effect = self.find_turn
        self.rpc.run_turns.side_effect = self.run_turns

    def find_turn(self, root, marker, timeout=120):
        self.lookups.append((root, marker))
        return self.history[(root, marker)].copy()

    def run_turns(self, prompts, timeout=120, output_schema=None):
        self.dispatches.append((output_schema, set(prompts)))
        if output_schema == work.PROPOSAL:
            return {
                self.roots[0]: json.dumps({'outcome': 'edit', 'summary': 'update a', 'edits': [
                    {'path': 'a.txt', 'before': 'before', 'after': 'after'}]}),
                self.roots[1]: json.dumps({'outcome': 'satisfied', 'summary': 'No change needed', 'edits': []}),
            }
        self.assertEqual(output_schema, work.REVIEW)
        if not self.history:
            self.assertEqual(set(prompts), set(self.roots))
            self.done, self.pending = [(root, prompt.splitlines()[0]) for root, prompt in prompts.items()]
            self.history[self.done] = {'status': 'completed', 'output': self.approval, 'turn_id': str(uuid4())}
            self.history[self.pending] = {'status': 'inProgress', 'output': '', 'turn_id': str(uuid4()), 'live': False}
            raise KeyboardInterrupt
        return dict.fromkeys(prompts, self.approval)

    def invoke(self, *action):
        with redirect_stdout(io.StringIO()):
            return work.main([*self.args, *action])

    def interrupt(self):
        with patch.object(sys, 'stdin', io.StringIO(json.dumps(self.plan))), self.assertRaises(KeyboardInterrupt):
            self.invoke('--plan', '-')
        self.assertEqual(self.dispatches, [(work.PROPOSAL, set(self.roots)), (work.REVIEW, set(self.roots))])
        self.dispatches.clear()
        self.assertEqual(self.invoke('--status'), 0)
        self.assertEqual(self.dispatches, [])
        self.assertEqual(self.source.read_bytes(), b'before')
        self.lookups.clear()
        return self.history[self.pending]

    def resume(self, expected, dispatches):
        self.assertEqual(self.invoke('--resume'), expected)
        self.assertEqual(self.rpc.start_root.call_count, 2)
        self.assertEqual(self.dispatches, dispatches)
        self.assertEqual(self.source.read_bytes(), b'after' if expected == 0 else b'before')

    def test_retry_only_inactive_review(self):
        self.interrupt()
        self.resume(0, [(work.REVIEW, {self.pending[0]})])
        self.assertTrue({self.done, self.pending}.issubset(self.lookups))

    def test_live_review_is_not_resent(self):
        self.interrupt()['live'] = True
        self.resume(1, [])
        self.assertIn(self.pending, self.lookups)

    def test_unknown_liveness_is_not_resent(self):
        self.interrupt().pop('live')
        self.resume(1, [])
        self.assertIn(self.pending, self.lookups)

    def test_both_reviews_completed_offline(self):
        pending = self.interrupt()
        pending.pop('live')
        pending.update(status='completed', output=self.approval)
        self.resume(0, [])

    def test_changed_read_dependency_prevents_application(self):
        pending = self.interrupt()
        pending.pop('live')
        pending.update(status='completed', output=self.approval)
        self.input.write_bytes(b'changed')
        self.resume(1, [])
        self.assertEqual(self.input.read_bytes(), b'changed')
