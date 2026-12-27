import unittest

import test_resume_reviews as f


class DispatchGuards(unittest.TestCase):
    def test_real_interruption_requires_explicit_resume_and_history_match(self):
        case = f.ResumeReviews()
        self.addCleanup(case.doCleanups)
        case.setUp()

        def interrupted(prompts, timeout, schema):
            try:
                return case.run_turns(prompts, timeout, schema)
            except KeyboardInterrupt:
                case.history[case.pending]['status'] = 'interrupted'
                err = f.work.PeerRPCError('review interrupted',
                                          completed_replies={case.done[0]: case.approval},
                                          failed_turns={case.pending[0]: 'stopped'})
                err.interrupted_turns = {case.pending[0]}
                raise err

        case.rpc.run_turns.side_effect = interrupted
        with f.patch.object(f.sys, 'stdin', f.io.StringIO(f.json.dumps(case.plan))):
            self.assertEqual(case.invoke('--plan', '-'), 1)
        self.assertEqual(len(case.dispatches), 2)
        case.dispatches.clear()
        case.rpc.run_turns.side_effect = case.run_turns
        case.resume(0, [(f.work.REVIEW, {case.pending[0]})])
        self.assertEqual(case.lookups, [case.pending])

    def test_verified_answer_is_durable_before_a_sibling_finishes(self):
        case = f.ResumeReviews()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.rpc.supports_dispatch_events = True

        def dispatch(prompts, timeout, schema):
            try:
                return case.run_turns(prompts, timeout, schema)
            except KeyboardInterrupt:
                for root, marker in (case.done, case.pending):
                    case.rpc.dispatch_event(root, 'sending', None)
                    case.rpc.dispatch_event(root, 'started', case.history[root, marker]['turn_id'])
                case.rpc.dispatch_event(case.done[0], 'verified', case.approval)
                raise

        case.rpc.run_turns.side_effect = dispatch
        case.interrupt()
        del case.history[case.done]
        case.resume(0, [(f.work.REVIEW, {case.pending[0]})])
        self.assertEqual(case.lookups, [case.pending])

    def test_unknown_permission_failure_does_not_poison_a_saved_review(self):
        case = f.ResumeReviews()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.rpc.supports_dispatch_events = True

        def dispatch(prompts, timeout, schema):
            try:
                return case.run_turns(prompts, timeout, schema)
            except KeyboardInterrupt:
                for root, marker in (case.done, case.pending):
                    case.rpc.dispatch_event(root, 'started', case.history[root, marker]['turn_id'])
                case.rpc.dispatch_event(case.done[0], 'verified', case.approval)
                raise

        case.rpc.run_turns.side_effect = dispatch
        pending = case.interrupt()
        case.rpc.find_turn.side_effect = f.work.PeerRPCError(
            "Cannot verify a historical reply", failed_turns={case.pending[0]: "Unbound failure"})
        case.resume(1, [])
        pending.update(status='completed', output=case.approval)
        case.rpc.find_turn.side_effect = case.find_turn
        case.resume(0, [])

    def test_completed_review_must_match_acknowledged_turn(self):
        case = f.ResumeReviews()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.rpc.supports_dispatch_events = True

        def dispatch(prompts, timeout, schema):
            if schema == f.work.REVIEW:
                for root in prompts:
                    case.rpc.dispatch_event(root, 'sending', None)
                    case.rpc.dispatch_event(root, 'started', 'ack-' + root)
            return case.run_turns(prompts, timeout, schema)

        case.rpc.run_turns.side_effect = dispatch
        pending = case.interrupt()
        case.history[case.done]['turn_id'] = 'ack-' + case.done[0]
        pending.update(status='completed', output=case.approval, turn_id='other-turn')
        case.resume(1, [])
        self.assertIn(case.pending, case.lookups)

        case.lookups.clear()
        pending['turn_id'] = 'ack-' + case.pending[0]
        case.resume(0, [])
        self.assertIn(case.pending, case.lookups)
