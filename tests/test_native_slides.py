"""Offline Desktop native presentation receipts. Content review remains separate."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

if __package__:
    from . import test_desktop_member as fixture
else:
    import test_desktop_member as fixture


PAGE = 'page_0123456789abcdef0123456789abcdef'
OTHER = 'page_' + 'b' * 32
REF = 'private-slide-ref'
URI = 'https://chatgpt.com/space/' + PAGE + '?account_id=abc'
CONNECT = 'connect_spaces_artifact'
SESSION = 'codex/artifactSession'
SUMMARY = SESSION + 'RunSummary'
READ, EDIT = 'space_slides', 'space_slides_edit'


def connect():
    item = fixture.call('codex_app', CONNECT)
    item['arguments'] = {'page_id': PAGE}
    item['result']['content'][0]['text'] = json.dumps({
        'metadata': {'document_type': 'granola_presentation', 'page_id': PAGE},
        'artifact_session': {'status': 'connected', 'artifactType': 'presentation',
                             'artifactRef': REF}})
    return item


def js(version=0, write=False, **flags):
    finished = dict(access='existing', artifactType='presentation', backing='spaces',
                    outcome='success', errorCode='none', failureDomain='none',
                    failureStage='none', changed=write, committed=write)
    finished.update(flags)
    item = fixture.call('artifact_session')
    item['arguments'] = {'code': '// private-code'}
    item['result']['content'][0]['text'] = 'private-output'
    item['result']['_meta'] = {
        SESSION: {'ok': True, 'schema': 'openai.artifact-session.result/v1',
                  'artifact': {'kind': 'presentation', 'ref': REF, 'stateVersion': version,
                               'externalTarget': {'uri': URI}}},
        SUMMARY: {'schema': 'openai.artifact-session.run-summary/v1',
                  'runs': [{'finished': finished}]}}
    return item


class NativeSlidesTests(unittest.TestCase):
    check = fixture.DesktopTests.check
    add_child = fixture.DesktopTests.add_child

    def setUp(self):
        fixture.DesktopTests.setUp(self)
        names = [n for n in fixture.NAMES if n != 'navigate_to_codex_page'] + [CONNECT]
        os.environ['CODEX_TEAM_PARENT_TOOLS'] = json.dumps(['mcp__codex_app__' + n for n in names])
        self.job = dict(fixture.JOB, tools=[READ], page_id=PAGE)

    def start(self):
        self.request, self.record = self.desktop.prepare(self.rpc, deepcopy(self.job), 30)
        return self.request

    def delivery(self, *items):
        turn = fixture.DesktopTests.delivery(self)
        turn['items'][1:-1] = items
        return turn

    def receipt(self, status, expected=fixture.TURN):
        result = self.check(expected)
        self.assertEqual(result['status'], status)
        calls = result['calls']
        counters = [calls, result.get('failures'), *[
            (row.get('calls'), row.get('failures')) for row in result.get('agents', {}).values()]]
        for private in (PAGE, OTHER, REF, 'account_id', 'private-output', 'private-code', SESSION):
            self.assertNotIn(private, json.dumps(counters))
        return calls

    def test_read_and_lost_ack(self):
        self.delivery(connect(), js())
        for expected in (fixture.TURN, None):
            calls = self.receipt('received', expected)
            self.assertEqual(calls['space_slides_read'], 1)
            self.assertFalse(calls.get('space_slides_commit'))
            self.assertFalse(calls.get('space_slides_readback'))
        self.assertEqual(self.rpc.calls.count('start'), 1)

    def test_edit_requires_ordered_versioned_readback(self):
        self.job['tools'] = [EDIT]
        turn = self.delivery(connect(), js(2), js(5, True), js(5))
        calls = self.receipt('received')
        self.assertTrue(calls['space_slides_read'])
        self.assertEqual(calls['space_slides_commit'], 1)
        self.assertEqual(calls['space_slides_readback'], 1)
        for i, items in enumerate((
                [js(2)], [js(2), js(5, True)], [js(5, True), js(5)],
                [js(2), js(5), js(5, True)], [js(2), js(2, True), js(2)],
                [js(2), js(1, True), js(1)], [js(2), js(5, True), js(4)],
                [js(2), js(5, True), js(6)], [js(2), js(5, True), js(5), js(6, True)])):
            with self.subTest(case=i):
                turn['items'][1:-1] = [connect(), *items]
                self.receipt('unverified')
        for index in (1, 2, 3):
            for field, value in [('ref', 'different'), ('externalTarget', {'uri': URI.replace(PAGE, OTHER)})]:
                with self.subTest(index=index, field=field):
                    items = [connect(), js(2), js(5, True), js(5)]
                    items[index]['result']['_meta'][SESSION]['artifact'][field] = value
                    turn['items'][1:-1] = items
                    self.receipt('unverified')

    def test_connection_required_in_same_turn_before_js(self):
        turn = self.delivery()
        self.rpc.pages[fixture.ROOT_ID]['data'][1]['items'].insert(0, connect())
        for items in ([js()], [js(), connect()], [connect()], []):
            with self.subTest(length=len(items)):
                turn['items'][1:-1] = items
                self.receipt('unverified')
        raw = connect()['result']['content'][0]['text']
        for text in (raw.replace(PAGE, OTHER), raw.replace(REF, 'different'),
                     raw.replace('connected', 'pending'), raw.replace('granola_presentation', 'other'),
                     raw.replace('"presentation"', '"document"'), raw + ' trailing',
                     raw.replace('"page_id":', '"page_id":"wrong","page_id":')):
            with self.subTest(text=text):
                item = connect()
                item['result']['content'][0]['text'] = text
                turn['items'][1:-1] = [item, js()]
                self.receipt('unverified')

    def test_exact_protocol(self):
        turn = self.delivery()
        for index in (0, 1):
            for path, value in [
                    (('server',), 'other'), (('tool',), 'other'), (('status',), 'failed'),
                    (('error',), {'message': 'private-output'}), (('result', 'isError'), True),
                    (('result', 'content'), []), (('result', 'content', 0, 'type'), 'image')]:
                with self.subTest(index=index, path=path):
                    items = [connect(), js()]
                    field = items[index]
                    for key in path[:-1]:
                        field = field[key]
                    field[path[-1]] = value
                    turn['items'][1:-1] = items
                    self.receipt('unverified')
        extra = connect()
        extra['result']['content'].append({'type': 'text', 'text': '{}'})
        copied = js()
        copied['result']['content'][0]['text'] = json.dumps(copied['result'].pop('_meta'))
        for items in ([extra, js()], [dict(connect(), arguments={'page_id': OTHER}), js()],
                      [connect(), copied]):
            turn['items'][1:-1] = items
            self.receipt('unverified')

    def test_uncertain_or_mutating_calls_invalidate_clean_read(self):
        turn = self.delivery()
        bad = [js(1, True), js(changed=True), js(committed=True), js(changed=0),
               js(committed=0), js(outcome='failed'), js(outcome='unknown'),
               js(errorCode='unknown'), js(failureDomain='service'), js(failureStage='save'),
               js(access='new'), js(backing='local'), js(artifactType='document'),
               dict(js(), status='failed')]
        for version in (-1, True, 1.5, '1', None):
            bad.append(js(version))
        for key, changes in [(SESSION, {'schema': 'wrong'}), (SESSION, {'ok': 1}),
                             (SUMMARY, {'schema': 'wrong'}), (SUMMARY, {'runs': []}),
                             (SUMMARY, {'runs': [{'finished': {}}]})]:
            item = js()
            item['result']['_meta'][key].update(changes)
            bad.append(item)
        for key in (SESSION, SUMMARY):
            item = js()
            del item['result']['_meta'][key]
            bad.append(item)
        for changes in ({'kind': 'document'}, {'ref': 'different'}, {'externalTarget': {}},
                        {'externalTarget': {'uri': URI.replace('chatgpt.com', 'chatgpt.com.example.org')}}):
            item = js()
            item['result']['_meta'][SESSION]['artifact'].update(changes)
            bad.append(item)
        mixed = js()
        mixed['result']['_meta'][SUMMARY]['runs'].extend(js(outcome='failed')['result']['_meta'][SUMMARY]['runs'])
        bad.append(mixed)
        for i, item in enumerate(bad):
            with self.subTest(case=i):
                turn['items'][1:-1] = [connect(), js(), item]
                self.receipt('unverified')

    def test_child_cannot_supply_readback_or_connection(self):
        self.job['tools'] = [EDIT]
        turn = self.delivery(connect(), js(), js(1, True))
        child = self.add_child(turn, fixture.MIDDLE, fixture.ROOT_ID)
        child['items'] = [connect(), js(1), fixture.agent('child')]
        self.receipt('unverified')
        turn['items'][2:-1] = [js(), js(1, True), js(1)]
        child['items'] = [connect(), fixture.agent('child')]
        self.receipt('unverified')

    def test_preflight_denials(self):
        for mode in (READ, EDIT):
            self.job['tools'] = [mode]
            for page in (None, PAGE.upper(), PAGE + '\n', URI):
                with self.subTest(mode=mode, page=page), self.assertRaises(ValueError):
                    self.desktop.prepare(self.rpc, dict(self.job, page_id=page), 30)
            missing = deepcopy(self.job)
            del missing['page_id']
            with self.assertRaises(ValueError):
                self.desktop.prepare(self.rpc, missing, 30)
            for tools in ([mode, mode], [mode, 'iab'], ['stitch', mode], [READ, EDIT]):
                with self.subTest(tools=tools), self.assertRaises(ValueError):
                    self.desktop.prepare(self.rpc, dict(self.job, tools=tools), 30)
            names = ['mcp__codex_app__' + n for n in fixture.NAMES]
            with patch.dict(os.environ, CODEX_TEAM_PARENT_TOOLS=json.dumps(names)), self.assertRaises(ValueError):
                self.start()
            plugin = self.rpc.config['plugins'][fixture.APP]
            with patch.dict(plugin, mcp_servers={'codex_app': {'disabled_tools': [CONNECT]}}), self.assertRaises(ValueError):
                self.start()
            for server in ({'enabled': False}, {'disabled_tools': ['js']}, {'enabled_tools': ['other']}):
                with patch.dict(self.rpc.config, mcp_servers={'artifact_session': server}), self.assertRaises(ValueError):
                    self.start()
        self.assertNotIn('start', self.rpc.calls)
