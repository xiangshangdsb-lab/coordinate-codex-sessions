"""Behavioral regressions for authorized Desktop Space web verification."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

if __package__:
    from . import test_desktop_member as fixture
else:
    import test_desktop_member as fixture


PAGE = 'page_0123456789abcdef0123456789abcdef'
OTHER = 'page_' + 'b' * 32
URL = 'https://chatgpt.com/space/' + PAGE
SELECT = '# Selected Browser\n- Type: extension\n'
IAB = '# Selected Browser\n- Type: iab\n'
TAB = 'Browser tab: 1567669712, Title: "ChatGPT Space", URL: "' + URL + '".'
JOB = dict(fixture.JOB, tools=['space_web'], page_id=PAGE,
           goal='The user authorizes official web verification of this document only.')


def js(text, **changes):
    item = fixture.call('cua_repl')
    item['result']['content'][0]['text'] = text
    item.update(changes)
    return item


class SpaceWebTests(unittest.TestCase):
    setUp = fixture.DesktopTests.setUp
    check = fixture.DesktopTests.check
    add_child = fixture.DesktopTests.add_child

    def start(self):
        self.request, self.record = self.desktop.prepare(self.rpc, deepcopy(JOB), 30)
        return self.request

    def delivery(self, *items):
        turn = fixture.DesktopTests.delivery(self)
        turn['items'][1:-1] = items
        return turn

    def reject(self, expected=fixture.TURN, no_credit=True):
        try:
            result = self.check(expected)
        except ValueError:
            return None
        self.assertEqual(result['status'], 'unverified')
        if no_credit:
            self.assertFalse(result.get('calls', {}).get('space_web_page'))
        return result

    def received(self, expected=fixture.TURN):
        result = self.check(expected)
        self.assertEqual(result['status'], 'received')
        self.assertEqual(result['turn_id'], fixture.TURN)
        self.assertTrue(result['calls']['space_web_page'])
        self.assertEqual(result['answer'], 'done')
        return result

    def test_only_standalone_web_requires_canonical_page_before_start(self):
        missing = dict(JOB)
        del missing['page_id']
        invalid = [missing]
        for value in (None, False, 42, [PAGE], '', PAGE[5:], PAGE[:-1], PAGE + '0',
                      PAGE.upper(), 'page_' + 'A' * 32, 'page_' + 'g' * 32,
                      URL, PAGE + '?x', PAGE + '#x', PAGE + '/', PAGE + '\n',
                      PAGE + '\r\n', ' ' + PAGE, PAGE + ' '):
            invalid.append(dict(JOB, page_id=value))
        for tools in (['iab'], ['artifact_session'], ['iab', 'artifact_session'],
                      ['iab', 'space_web'], ['space_web', 'artifact_session'],
                      ['space_web', 'space_web'], 'space_web', []):
            invalid.append(dict(JOB, tools=tools))
        invalid.append(dict(fixture.JOB, page_id=None))
        for job in invalid:
            with self.subTest(job=job), self.assertRaises(ValueError):
                self.desktop.prepare(self.rpc, deepcopy(job), 30)
        self.assertNotIn('start', self.rpc.calls)

    def test_extension_without_iab_or_navigation_and_bound_prompt(self):
        self.rpc.config['features'] = {'in_app_browser': False}
        self.rpc.config['plugins'][fixture.APP]['mcp_servers'] = {
            'codex_app': {'disabled_tools': ['navigate_to_codex_page']}}
        names = ['mcp__codex_app__' + name for name in fixture.NAMES
                 if name != 'navigate_to_codex_page']
        with patch.dict(os.environ, CODEX_TEAM_PARENT_TOOLS=json.dumps(names)):
            self.delivery(js(SELECT + TAB))
            self.received()
        rules, body = self.request['prompt'].rsplit('\n', 1)
        task = json.loads(body)
        for bound in (task, self.record):
            self.assertEqual(bound['tools'], ['space_web'])
            self.assertEqual(bound['page_id'], PAGE)
        self.assertEqual(task['goal'], JOB['goal'])
        self.assertIn(URL, rules)
        for concept in (r'extension', r'log(?:ged)?[ -]?in|sign(?:ed)?[ -]?in|authenticat',
                        r'title', r'(?:single|one|sole|only)[ -]writer|exclusive writ',
                        r'unknown|unexpected|unrecognized|unrecognised|unaccounted|unfamiliar',
                        r'sav', r're[ -]?open', r'credential', r'native|artifact_session'):
            self.assertRegex(rules.lower(), concept)

    def test_browser_denials_before_start(self):
        plugins = self.rpc.config['plugins']
        denied = [{'features': {'browser_use': False}}]
        for server in ({'enabled': False}, {'disabled_tools': ['js']},
                       {'enabled_tools': ['js_reset']}):
            denied.append({'mcp_servers': {'cua_repl': server}})
        for name in ('browser', 'unified-computer-use'):
            key = name + '@openai-bundled'
            for config in ({'enabled': False},
                           {'mcp_servers': {'cua_repl': {'disabled_tools': ['js']}}}):
                denied.append({'plugins': {**plugins, key: config}})
            self.rpc.host_permissions.disabled_plugins.append(key)
            try:
                with self.subTest(disabled=key), self.assertRaises(ValueError):
                    self.start()
            finally:
                self.rpc.host_permissions.disabled_plugins.pop()
        for config in denied:
            with self.subTest(config=config), patch.dict(self.rpc.config, config), self.assertRaises(ValueError):
                self.start()
        self.assertNotIn('start', self.rpc.calls)


    def test_json_browser_receipt_ties_header_to_exact_url_and_tab(self):
        """A compact desktop envelope. Tab summaries may omit the path."""
        payload = {
            'content': [
                {'type': 'text', 'text': 'Browser documentation\n\n# Selected Browser\n'
                                         '- Name: Edge\n- Type: extension\n- ID: 1\n'},
                {'type': 'text', 'text': TAB + '\n0 AXWebArea ChatGPT Space'},
            ],
            'isError': False,
            '_meta': {
                'browser_use': {'url': URL}, 'codex/browserUse': True,
                'codex/toolSurface': {
                    'kind': 'browserUse', 'backend': 'chrome', 'browserFamily': 'edge',
                    'openTabIds': ['1567669712'], 'openTabs': [
                        {'id': 1567669712, 'title': 'Sample', 'url': 'https://chatgpt.com/'}]},
                'private': 'not-for-report',
            },
        }
        encode = lambda obj: json.dumps(obj, separators=(',', ':'))
        turn = self.delivery(js(encode(payload)))
        direct = self.received()
        self.assertEqual(direct, self.received(None))
        self.assertNotIn('not-for-report', json.dumps(direct))
        self.assertNotIn('openTabIds', json.dumps(direct))
        for path, value in [
            (('isError',), True), (('isError',), 0),
            (('_meta',), None),
            (('_meta', 'codex/browserUse'), False),
            (('_meta', 'browser_use', 'url'), URL + '?other'),
            (('_meta', 'codex/toolSurface', 'kind'), 'other'),
            (('_meta', 'codex/toolSurface', 'backend'), 'iab'),
            (('_meta', 'codex/toolSurface', 'openTabIds'), ['1567669713']),
            (('content', 1, 'text'), TAB.replace(PAGE, OTHER)),
            (('content', 0, 'text'), IAB), (('content', 1, 'type'), 'image'),
            (('content',), [{'type': 'text', 'text': encode(payload)}]),
        ]:
            with self.subTest(path=path, value=str(value)[:28]):
                source = deepcopy(payload)
                field = source
                for part in path[:-1]:
                    field = field[part]
                field[path[-1]] = value
                turn['items'][1:-1] = [js(encode(source))]
                self.reject()
        for text in ('notice ' + encode(payload), encode(payload) + ' trailing',
                     encode(payload).replace('"isError":false', '"isError":true,"isError":false')):
            with self.subTest(text=text[:23]):
                turn['items'][1:-1] = [js(text)]
                self.reject()
        turn['items'][1:-1] = [js(encode(payload)), js(encode(dict(payload, isError=True)))]
        self.reject(no_credit=False)

    def test_json_browser_receipt_cannot_reuse_selection_after_backend_change(self):
        turn = self.delivery(js(SELECT), js(json.dumps({
            'content': [{'type': 'text', 'text': IAB}], 'isError': False,
            '_meta': {'codex/browserUse': True, 'browser_use': {'url': URL},
                      'codex/toolSurface': {'backend': 'iab', 'kind': 'browserUse',
                                            'openTabIds': ['1567669712']}},
        })), js(TAB))
        self.reject()
        turn['items'][1:-1] = [js(SELECT), js(TAB)]
        self.received()


    def test_json_escaped_browser_change_and_non_browser_logs(self):
        receipt = {
            'content': [{'type': 'text', 'text': IAB}], 'isError': False,
            '_meta': {'codex/browserUse': True, 'browser_use': {'url': URL},
                      'codex/toolSurface': {'backend': 'iab', 'kind': 'browserUse',
                                            'openTabIds': ['1567669712']}},
        }
        turn = self.delivery()
        for encoded in (json.dumps(receipt), json.dumps(json.dumps(receipt))):
            with self.subTest(encoded=encoded[:36]):
                turn['items'][1:-1] = [js(SELECT), js(encoded), js(TAB)]
                self.reject()
        for progress in ('{"progress":1}', '[info] browser ready',
                         '{"isError":true,"_meta":{"source":"log"}}'):
            with self.subTest(log=progress):
                turn['items'][1:-1] = [js(SELECT), js(progress), js(TAB)]
                self.received()


    def test_mixed_progress_and_plain_browser_lines_retain_order(self):
        turn = self.delivery(js(SELECT), js('[info] browser ready\n' + IAB), js(TAB))
        self.reject()
        self.reject(None)
        turn['items'][1:-1] = [js('[info] browser ready\n' + SELECT + TAB)]
        self.received()
        self.received(None)

    def test_lost_ack_recovered_without_resend_or_page_content(self):
        self.delivery(js(SELECT), js(TAB + '\nprivate-page-body'))
        result = self.received(None)
        self.assertEqual(result, self.received())
        for secret in ('do-not-copy', 'private-page-body', 'ChatGPT Space'):
            self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(self.rpc.calls.count('start'), 1)
        self.assertEqual(self.rpc.calls.count('prime'), 1)

    def test_real_tab_format_and_third_line_type(self):
        turn = self.delivery()
        for tab in (TAB, TAB[:-1], TAB.replace('ChatGPT Space', 'A different title')):
            with self.subTest(tab=tab):
                turn['items'][1:-1] = [js('# Selected Browser\n- ID: chrome\n- Name: Chrome\n'
                                          '- Type: extension\n' + tab)]
                self.received()

    def test_record_cannot_redirect_delivery_to_another_valid_document(self):
        turn = self.delivery(js(SELECT + TAB.replace(PAGE, OTHER)))
        self.reject()
        with patch.dict(self.record, page_id=OTHER):
            self.reject(None)
            self.reject()
        turn['items'][1] = js(SELECT + TAB)
        self.received()
        with patch.dict(self.record):
            del self.record['page_id']
            self.reject()
        with patch.dict(self.record, page_id=PAGE + '\n'):
            self.reject()
        envelope = turn['items'][0]
        with patch.dict(envelope, output=envelope['output'].replace(PAGE, OTHER)):
            self.reject(None)

    def test_status_rechecks_browser_access(self):
        self.delivery(js(SELECT + TAB))
        self.received()
        with patch.dict(self.rpc.config, features={'browser_use': False}):
            self.reject()

    def test_exact_target_and_whole_tab_line_required(self):
        turn = self.delivery()
        wrong_urls = (URL.replace(PAGE, OTHER), URL + '/', URL + '?q=1', URL + '#x',
                      URL.replace('chatgpt.com', 'chatgpt.com.example.org'),
                      URL.replace('chatgpt.com', 'chatgpt.com@example.org'),
                      URL.replace('https:', 'http:'), URL.replace('/space/', '/other/'))
        lines = [TAB.replace(URL, other) for other in wrong_urls]
        lines.extend([URL, 'log: ' + TAB, TAB + ' trailing log', 'Browser tab: ' + URL,
                      TAB.replace('1567669712', 'not-a-tab'), TAB.replace('URL:', 'Link:'),
                      TAB.replace('"' + URL + '"', URL), TAB.replace('Title: "ChatGPT Space", ', ''),
                      TAB.replace('ChatGPT Space', URL).replace('URL: "' + URL, 'URL: "https://example.org')])
        for line in lines:
            with self.subTest(line=line):
                turn['items'][1:-1] = [js(SELECT + line)]
                self.reject()

    def test_selection_order_window_switch_and_reset(self):
        turn = self.delivery()
        for items in ([js(TAB)], [js(TAB + '\n' + SELECT)], [js(IAB + TAB)],
                      [js('log: ' + SELECT + TAB)], [js('- Type: extension\n' + TAB)],
                      [js('# Selected Browser\n1\n2\n3\n- Type: extension\n' + TAB)],
                      [js(SELECT + IAB + TAB)], [js(SELECT), js(IAB), js(TAB)],
                      [js(SELECT), js('# Selected Browser\n- Type: other\n' + TAB)],
                      [js(SELECT), fixture.call('cua_repl', 'js_reset'), js(TAB)]):
            with self.subTest(items=items):
                turn['items'][1:-1] = items
                self.reject()
        turn['items'][1:-1] = [js(IAB + SELECT + TAB)]
        self.received()

    def test_only_successful_cua_js_text_is_evidence(self):
        turn = self.delivery()
        text = SELECT + TAB
        failed = js(text)
        failed['result']['isError'] = True
        for item in (failed, js(text, status='failed'), js(text, error={'message': 'failed'}),
                     js(text, server='artifact_session'), js(text, tool='js_add_node_module_dir'),
                     js(text, result={'content': [{'type': 'image', 'text': text}]}),
                     js('plain log', arguments={'code': text}),
                     {'type': 'agentMessage', 'phase': 'commentary', 'text': text}):
            with self.subTest(item=item):
                turn['items'][1:-1] = [item]
                self.reject()
        turn['items'][1:-1] = [js(SELECT, status='failed'), js(TAB)]
        self.reject()
        turn['items'][1:-1] = [js(SELECT + TAB), js('failed', status='failed')]
        self.reject(no_credit=False)

    def test_warmup_selection_does_not_cross_turns(self):
        self.delivery(js(TAB))
        warm = self.rpc.pages[fixture.ROOT_ID]['data'][1]
        warm['items'].insert(0, js(SELECT))
        self.reject()

    def test_descendant_cannot_supply_root_evidence_or_inherit_selection(self):
        turn = self.delivery(js(SELECT))
        child = self.add_child(turn, fixture.MIDDLE, fixture.ROOT_ID)
        child['items'] = [js(SELECT + TAB), fixture.agent('child')]
        self.reject()
        child['items'] = [js(TAB), fixture.agent('child')]
        result = self.reject()
        if result is not None:
            details = result.get('agents', {}).get(fixture.MIDDLE, {})
            self.assertFalse(details.get('calls', {}).get('space_web_page'))
        turn['items'][2] = js(SELECT + TAB)
        child['items'] = [js(SELECT), fixture.agent('child')]
        turn['items'].insert(-1, dict(type='subAgentActivity', kind='interacted',
                                     agentThreadId=fixture.MIDDLE))
        self.rpc.node(fixture.MIDDLE, fixture.ROOT_ID, str(uuid4()),
                      [js(TAB), fixture.agent('follow-up')])
        result = self.received()
        self.assertFalse(result['agents'][fixture.MIDDLE]['calls'].get('space_web_page'))
