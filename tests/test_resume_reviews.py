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
        return self.history.get(self.pending)

    def resume(self, expected, dispatches):
        self.assertEqual(self.invoke('--resume'), expected)
        self.assertEqual(self.rpc.start_root.call_count, 2)
        self.assertEqual(self.dispatches, dispatches)
        self.assertEqual(self.source.read_bytes(), b'after' if expected == 0 else b'before')

    def test_retry_only_inactive_review(self):
        self.interrupt()
        self.resume(0, [(work.REVIEW, {self.pending[0]})])
        self.assertTrue({self.done, self.pending}.issubset(self.lookups))

    def interrupt_with_constraints(self):
        self.plan.update(deliverables=['Updated document', 'Review evidence'],
                         acceptance=['Both reviews approved', 'Keep input unchanged'])
        self.plan['tasks'][0].update(deliverables=['Revised a.txt'],
                                     acceptance=['Replace before with after', 'Preserve input.txt'])
        self.interrupt()
        path = Path(self.args[3]) / 'plan.json'
        stored = json.loads(path.read_text(encoding='utf-8'))
        for field in ('deliverables', 'acceptance'):
            self.assertEqual(stored.get(field), self.plan[field])
            self.assertEqual(stored['tasks'][0].get(field), self.plan['tasks'][0][field])
        return path, stored

    def test_resume_preserves_constraints_and_completes_missing_review(self):
        path, stored = self.interrupt_with_constraints()
        self.resume(0, [(work.REVIEW, {self.pending[0]})])
        self.assertTrue({self.done, self.pending}.issubset(self.lookups))
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), stored)
        self.assertEqual(self.input.read_bytes(), b'original')
        result = json.loads((path.parent / 'result.json').read_text(encoding='utf-8'))
        self.assertEqual(result['status'], 'applied')
        self.assertEqual([row['path'] for row in result['changed_files']], ['a.txt'])

    def test_changed_plan_acceptance_blocks_resume(self):
        path, stored = self.interrupt_with_constraints()
        stored['acceptance'][1] = 'Allow input changes'
        path.write_text(json.dumps(stored), encoding='utf-8')
        self.resume(1, [])
        self.assertEqual(self.input.read_bytes(), b'original')

    def test_changed_task_acceptance_blocks_resume(self):
        path, stored = self.interrupt_with_constraints()
        stored['tasks'][0]['acceptance'][0] = 'Keep the old text'
        path.write_text(json.dumps(stored), encoding='utf-8')
        self.resume(1, [])
        self.assertEqual(self.input.read_bytes(), b'original')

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

    def test_repeated_resume_while_live_then_finished(self):
        pending = self.interrupt()
        pending['live'] = True
        self.resume(1, [])
        self.resume(1, [])
        pending.update(status='completed', output=self.approval)
        self.resume(0, [])
        self.resume(0, [])

    def test_history_failure_cannot_be_reissued_as_a_missing_review(self):
        pending = self.interrupt()
        pending.update(status='failed', error='genuine failure')
        self.resume(1, [])
        self.assertIn(self.pending, self.lookups)
        self.resume(1, [])

    def test_replacement_with_identical_contents_is_still_drift(self):
        self.interrupt()
        other = self.input.with_suffix('.replacement')
        other.write_bytes(self.input.read_bytes())
        other.replace(self.input)
        self.resume(1, [])
        self.assertFalse(self.lookups)

    def test_missing_history_cannot_authorize_resend(self):
        self.interrupt()
        self.rpc.find_turn.side_effect = lambda *a, **kw: None
        self.resume(1, [])
        self.rpc.find_turn.assert_called()

    def test_interruption_after_rejection_reopens_entire_changed_set(self):
        self.interrupt()
        self.history[self.done]['output'] = json.dumps({'approved': False, 'reason': 'Needs revision'})
        self.history[self.pending].update(status='completed', output=self.approval)
        author = self.roots[0]
        author_reply = json.dumps({'outcome': 'edit', 'summary': 'revised', 'edits': [
            {'path': 'a.txt', 'before': 'before', 'after': 'after'}]})

        def revision(prompts, timeout, schema):
            self.dispatches.append((schema, set(prompts)))
            if schema == work.PROPOSAL:
                self.assertIn('Needs revision', prompts[author])
                return {author: author_reply}
            return dict.fromkeys(prompts, self.approval)

        self.rpc.run_turns.side_effect = revision
        self.resume(0, [(work.PROPOSAL, {author}), (work.REVIEW, set(self.roots))])

    def test_damaged_checkpoint_cannot_authorize_new_dispatch(self):
        self.interrupt()
        path = Path(self.args[3]) / 'dispatch.json'
        path.write_bytes(path.read_bytes().replace(b'Checked candidate', b'Forged').replace(
            b'No change needed', b'Altered evidence'))
        self.resume(1, [])
        self.assertFalse(self.lookups)

    def test_unsent_sibling_can_continue_after_coordinator_stops_before_send(self):
        self.rpc.supports_dispatch_events = True
        original = self.run_turns

        def first(prompts, timeout, schema):
            if schema == work.REVIEW:
                self.dispatches.append((schema, set(prompts)))
                self.done, self.pending = [(r, p.splitlines()[0]) for r, p in prompts.items()]
                self.rpc.dispatch_event(self.done[0], 'sending', None)
                self.rpc.dispatch_event(self.done[0], 'started', 'reviewed-turn')
                self.history[self.done] = {'status': 'completed', 'output': self.approval,
                                           'turn_id': 'reviewed-turn'}
                raise KeyboardInterrupt
            return original(prompts, timeout, schema)

        self.rpc.run_turns.side_effect = first
        self.interrupt()
        self.rpc.run_turns.side_effect = original
        self.resume(0, [(work.REVIEW, {self.pending[0]})])
        self.assertNotIn(self.pending, self.lookups)

    def test_recheck_pending_child_does_not_resume_use_or_overwrite_roots(self):
        self.interrupt().update(status='completed', output=self.approval)
        self.resume(0, [])
        run = Path(self.args[3])
        before = {n: (run / n).read_bytes() for n in ('progress.json', 'transaction.json', 'result.json')}
        child = str(uuid4())
        from native_agents import NativeAgents
        ledger = NativeAgents(run / 'native-agents.json', set(self.roots))
        ledger.item(self.roots[0], 'parent', {'type': 'subAgentActivity', 'kind': 'started',
                                              'id': 'spawn', 'agentThreadId': child})
        self.rpc.reset_mock()
        def history(method, params, *args, **kwargs):
            self.assertEqual(params['threadId'], child)
            if method == 'thread/read':
                return {'thread': {'id': child, 'parentThreadId': self.roots[0]}}
            self.assertEqual(method, 'thread/turns/list')
            return {'data': [{'status': 'completed', 'id': 'child-turn', 'items': []}]}
        self.rpc._request.side_effect = history
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(work.main([*self.args, '--refresh-agents']), 0)
        self.assertEqual(json.loads(out.getvalue())['native_agents'][child]['status'], 'completed')
        self.assertTrue(self.rpc._request.called)
        self.rpc.start_root.assert_not_called()
        self.rpc.resume_root.assert_not_called()
        self.rpc.run_turns.assert_not_called()
        self.assertEqual(before, {n: (run / n).read_bytes() for n in before})

    def test_changed_read_dependency_prevents_application(self):
        pending = self.interrupt()
        pending.pop('live')
        pending.update(status='completed', output=self.approval)
        self.input.write_bytes(b'changed')
        self.resume(1, [])
        self.assertEqual(self.input.read_bytes(), b'changed')
