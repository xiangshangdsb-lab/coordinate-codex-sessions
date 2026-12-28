"""Offline Desktop Stitch probe receipts."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

if __package__:
    from . import test_desktop_member as fixture
else:
    import test_desktop_member as fixture


PROJECTS, SYSTEMS = 'list_projects', 'list_design_systems'
PAGE = 'page_' + 'a' * 32
JOB = dict(fixture.JOB, tools=['stitch'])


def probe(name):
    item = fixture.call('stitch', name)
    item['arguments'] = {'pageSize': 1} if name == PROJECTS else {}
    item['result'] = {'content': [{'type': 'text', 'text': '{}'}], 'structuredContent': {}}
    return item


def slides(edit):
    connect = fixture.call('codex_app', 'connect_spaces_artifact')
    connect['arguments'] = {'page_id': PAGE}
    connect['result']['content'][0]['text'] = json.dumps({
        'metadata': {'document_type': 'granola_presentation', 'page_id': PAGE},
        'artifact_session': {'status': 'connected', 'artifactType': 'presentation', 'artifactRef': 'ref1'}})
    items = [connect]
    for version, changed in ([(1, False), (2, True), (2, False)] if edit else [(1, False)]):
        js = fixture.call('artifact_session')
        js['arguments'] = {'code': '/* offline */'}
        js['result']['_meta'] = {
            'codex/artifactSession': {
                'schema': 'openai.artifact-session.result/v1', 'ok': True,
                'artifact': {'kind': 'presentation', 'ref': 'ref1', 'stateVersion': version,
                             'externalTarget': {'uri': 'https://chatgpt.com/space/' + PAGE + '?account_id=abc'}}},
            'codex/artifactSessionRunSummary': {
                'schema': 'openai.artifact-session.run-summary/v1',
                'runs': [{'finished': dict(access='existing', artifactType='presentation', backing='spaces',
                                           outcome='success', errorCode='none', failureDomain='none',
                                           failureStage='none', changed=changed, committed=changed)}]}}
        items.append(js)
    return items


class StitchTests(unittest.TestCase):
    check = fixture.DesktopTests.check
    add_child = fixture.DesktopTests.add_child

    def setUp(self):
        fixture.DesktopTests.setUp(self)
        self.job = deepcopy(JOB)
        self.rpc.config['mcp_servers'] = {'stitch': {'enabled': True, 'enabled_tools': [PROJECTS, SYSTEMS]}}

    def start(self):
        self.request, self.record = self.desktop.prepare(self.rpc, deepcopy(self.job), 30)
        return self.request

    def delivery(self, *items):
        turn = fixture.DesktopTests.delivery(self)
        turn['items'][1:-1] = items
        return turn

    def test_empty_account_and_private_results(self):
        projects = probe(PROJECTS)
        self.delivery(projects, probe(SYSTEMS))
        result = self.check()
        self.assertEqual(result['status'], 'received')
        self.assertEqual(result, self.check(None))
        self.assertEqual(result['calls'], {'stitch.list_projects': 1, 'stitch.list_design_systems': 1})
        data = {'projects': [{'name': 'projects/private-marker'}], 'nextPageToken': 'token-marker'}
        projects['result'].update(structuredContent=data, content=[{'type': 'text', 'text': json.dumps(data)}],
                                  _meta={'auth': 'auth-marker'})
        private = self.check()
        self.assertEqual(private['status'], 'received')
        self.assertEqual(private['calls'], result['calls'])
        self.assertNotIn('-marker', json.dumps(private))

    def test_each_root_probe_required(self):
        turn = self.delivery()
        for name, other in ((PROJECTS, SYSTEMS), (SYSTEMS, PROJECTS)):
            copied = dict(type='agentMessage', phase='commentary', text=json.dumps(probe(name)))
            for replacement in ([], [probe(other)], [dict(probe(name), server='other')], [copied]):
                with self.subTest(name=name, replacement=replacement):
                    turn['items'][1:-1] = [probe(other), *replacement]
                    result = self.check()
                    self.assertEqual(result['status'], 'unverified')
                    self.assertFalse(result['calls'].get('stitch.' + name))

    def test_bad_probe_even_alongside_success(self):
        turn = self.delivery(probe(PROJECTS), probe(SYSTEMS))
        for name in (PROJECTS, SYSTEMS):
            item = probe(name)
            result = item['result']
            invalid = [dict(item, status='failed'), dict(item, error={'message': 'error-marker'}),
                       dict(item, result=None), dict(item, result={'content': result['content']}),
                       dict(item, result=dict(result, isError=True))]
            invalid.extend(dict(item, result=dict(result, structuredContent=value))
                           for value in (None, [], False, '{}'))
            for bad in invalid:
                with self.subTest(bad=bad):
                    other = SYSTEMS if name == PROJECTS else PROJECTS
                    turn['items'][1:-1] = [bad, probe(other)]
                    self.assertEqual(self.check()['status'], 'unverified')
                    turn['items'].insert(-1, probe(name))
                    observed = self.check()
                    self.assertEqual(observed['status'], 'unverified')
                    self.assertNotIn('error-marker', json.dumps(observed))

    def test_child_cannot_supply_evidence_or_hide_failure(self):
        turn = self.delivery(probe(PROJECTS))
        child = self.add_child(turn, fixture.MIDDLE, fixture.ROOT_ID)
        child['items'] = [probe(SYSTEMS), fixture.agent('child')]
        self.assertEqual(self.check()['status'], 'unverified')
        turn['items'].insert(-1, probe(SYSTEMS))
        self.assertEqual(self.check()['status'], 'received')
        child['items'][0]['status'] = 'failed'
        self.assertEqual(self.check()['status'], 'unverified')

    def test_config_before_start(self):
        for servers in ({}, {'stitch': {'enabled': False}},
                        *({'stitch': {'enabled_tools': [name]}} for name in (PROJECTS, SYSTEMS)),
                        *({'stitch': {'enabled_tools': [PROJECTS, SYSTEMS], 'disabled_tools': [name]}}
                          for name in (PROJECTS, SYSTEMS))):
            with self.subTest(servers=servers), patch.dict(self.rpc.config, mcp_servers=servers):
                with self.assertRaises(ValueError):
                    self.start()
        self.assertNotIn('start', self.rpc.calls)

    def test_unsupported_combinations_before_start(self):
        names = json.loads(os.environ['CODEX_TEAM_PARENT_TOOLS'])
        names.append('mcp__codex_app__connect_spaces_artifact')
        os.environ['CODEX_TEAM_PARENT_TOOLS'] = json.dumps(names)
        for tools in (['stitch', 'stitch'], ['iab', 'stitch'], ['artifact_session', 'stitch'],
                      ['space_web', 'stitch'], ['stitch', 'space_slides'], ['stitch', 'space_slides_edit'],
                      ['stitch']):
            with self.subTest(tools=tools), self.assertRaises(ValueError):
                job = dict(JOB, tools=tools)
                if tools == ['stitch'] or any(t.startswith('space_') for t in tools):
                    job['page_id'] = PAGE
                self.desktop.prepare(self.rpc, job, 30)
        self.assertNotIn('start', self.rpc.calls)

    def test_legacy_ignores_unrequested_stitch(self):
        self.job = deepcopy(fixture.JOB)
        self.rpc.config['mcp_servers']['stitch'] = {'enabled': False}
        self.delivery(fixture.call('artifact_session'), fixture.call('cua_repl'),
                      dict(probe(PROJECTS), status='failed'))
        result = self.check()
        self.assertEqual(result['status'], 'received')
        self.assertNotIn('stitch.', json.dumps(result['calls']))

    def combined(self, mode):
        self.job = dict(JOB, tools=[mode, 'stitch'], page_id=PAGE)
        names = json.loads(os.environ['CODEX_TEAM_PARENT_TOOLS'])
        names.append('mcp__codex_app__connect_spaces_artifact')
        native = slides(mode == 'space_slides_edit')
        both = [probe(PROJECTS), probe(SYSTEMS)]
        with patch.dict(os.environ, CODEX_TEAM_PARENT_TOOLS=json.dumps(names)):
            turn = self.delivery(*native, *both)
            self.assertEqual(self.check()['status'], 'received')
            for partial in (native + both[:1], native + both[1:], both, native[:-1] + both):
                turn['items'][1:-1] = partial
                self.assertEqual(self.check()['status'], 'unverified')

    def test_combined_read(self):
        self.combined('space_slides')

    def test_combined_edit(self):
        self.combined('space_slides_edit')
