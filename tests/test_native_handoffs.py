"""Test per-actor isolation without denying delegated work."""
import json
import unittest

if __package__:
    from . import test_desktop_member as fixture, test_native_slides as slides, test_stitch_receipts as stitch
else:
    import test_desktop_member as fixture
    import test_native_slides as slides
    import test_stitch_receipts as stitch


class NativeHandoffTests(unittest.TestCase):
    setUp = slides.NativeSlidesTests.setUp
    delivery = slides.NativeSlidesTests.delivery
    start = slides.NativeSlidesTests.start
    check = fixture.DesktopTests.check
    add_child = fixture.DesktopTests.add_child

    def tree(self):
        self.job['tools'] = [slides.EDIT]
        root = self.delivery(slides.connect(), slides.js(), slides.js(1, True), slides.js(1))
        middle = self.add_child(root, fixture.MIDDLE, fixture.ROOT_ID)
        middle['items'] = [slides.connect(), slides.js(1), slides.js(2, True), slides.js(2),
                           fixture.agent('middle')]
        leaf = self.add_child(middle, fixture.LEAF, fixture.MIDDLE)
        leaf['items'] = [slides.connect(), slides.js(2), slides.js(3, True), slides.js(3),
                         fixture.agent('leaf')]
        return root, middle, leaf

    def test_independent_authorized_edits_verified_for_each_actor(self):
        self.tree()
        result = self.check()
        self.assertEqual(result['status'], 'received')
        self.assertEqual(self.check(None), result)
        for actor in (result, *result['agents'].values()):
            self.assertFalse(actor['failures'])
            self.assertEqual(actor['calls']['space_slides_commit'], 1)
            self.assertEqual(actor['calls']['space_slides_readback'], 1)

    def test_leaf_cannot_borrow_ancestor_readback_or_binding(self):
        _, _, leaf = self.tree()
        for index in (0, 3):
            with self.subTest(index=index):
                item = leaf['items'].pop(index)
                result = self.check()
                self.assertEqual(result['status'], 'unverified')
                self.assertTrue(result['agents'][fixture.LEAF]['failures'])
                leaf['items'].insert(index, item)

    def test_read_job_rejects_descendant_mutation(self):
        root = self.delivery(slides.connect(), slides.js())
        child = self.add_child(root, fixture.MIDDLE, fixture.ROOT_ID)
        child['items'] = [slides.connect(), slides.js(), slides.js(1, True), slides.js(1),
                          fixture.agent('child')]
        self.assertEqual(self.check()['status'], 'unverified')

    def test_prior_read_or_kernel_reset_cannot_rewind_a_binding(self):
        self.job['tools'] = [slides.EDIT]
        root = self.delivery()
        for prefix in ([slides.js(4), slides.js(1)],
                       [slides.js(1), fixture.call('artifact_session', 'js_reset')]):
            with self.subTest(prefix=len(prefix)):
                root['items'][1:-1] = [slides.connect(), *prefix, slides.js(2, True), slides.js(2)]
                self.assertEqual(self.check()['status'], 'unverified')

    def test_stitch_mismatched_text_and_structured_results_fail(self):
        import desktop_receipts
        for text in ('{"version":1,"version":2}', '{"version":true}', 'not-json'):
            item = stitch.probe(stitch.SYSTEMS)
            item['result']['content'][0]['text'] = text
            item['result']['structuredContent'] = {'version': 2}
            calls, failures = desktop_receipts.native_calls([item], ['stitch'], None)
            self.assertFalse(calls)
            self.assertTrue(failures)

    def test_stitch_json_types_cannot_be_substituted(self):
        import desktop_receipts
        item = stitch.probe(stitch.PROJECTS)
        payload = {'projects': [{'archived': True}]}
        item['result']['content'][0]['text'] = json.dumps(payload)
        item['result']['structuredContent'] = {'projects': [{'archived': 1}]}
        calls, failures = desktop_receipts.native_calls([item], ['stitch'], None)
        self.assertFalse(calls)
        self.assertTrue(failures)
