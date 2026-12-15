import unittest

import test_resume_reviews as f


class DispatchGuards(unittest.TestCase):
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
