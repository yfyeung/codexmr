"""Offline integration of saved/temporary providers, local masking and Responses."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from codexmr import cli, state
from codexmr.responses import _add_hint

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd


HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
MODEL = 'codex-upstream/gpt-5.5'
CATALOG = {'models': [{'slug': MODEL, 'visibility': 'list'}]}
ALIAS = re.compile(r'\{\{[A-Z0-9_]+_[a-z0-9]+\}\}')
REMOTE = 'https://example.org/repo'
TURN = {'turn_id': 'test-turn', 'workspaces': {'test': {'associated_remote_urls': [REMOTE], 'keep': 1}}}


def tool_texts(body):
    for item in body['input']:
        if item.get('type') in ('function_call_output', 'custom_tool_call_output'):
            output = item['output']
            return [output] if isinstance(output, str) else [part['text'] for part in output]
    return []


def event(kind, **data):
    return ('data: ' + json.dumps(dict(type=kind, **data)) + '\r\n\r\n').encode()


class Upstream(BaseHTTPRequestHandler):
    """Echo only what reached the upstream so restoration tests exercise the real worker."""

    def do_POST(self):
        data = self.rfile.read(int(self.headers['Content-Length']))
        if self.headers.get('Content-Encoding') == 'gzip':
            data = gzip.decompress(data)
        body = json.loads(data)
        self.server.requests.append((self.path, self.headers, body))
        if self.path not in ('/v1/responses', '/v1/responses/compact'):
            self.send_error(404)
            return
        texts = tool_texts(body)
        message = {'type': 'message', 'role': 'assistant',
                   'content': [{'type': 'output_text', 'text': text} for text in texts]}
        result = {'id': 'resp_test', 'object': 'response', 'status': 'completed', 'output': [message]}
        if body.get('stream'):
            kind = 'text/event-stream'
            if self.server.fail_first and len(self.server.requests) == 1:
                # A tool call from a failed attempt must never reach Codex.
                wire = event('response.output_item.done', item={'id': 'discarded-tool'})
                wire += event('response.failed', response={'status': 'failed',
                              'error': {'code': 'credit_balance_exhausted'}})
            else:
                # Split a placeholder, including its opening braces, across SSE events.
                match = ALIAS.search(texts[0]) if texts else None
                token = match[0] if match else 'unmasked'
                chunks = (token[:1], token[1:7], token[7:-1], token[-1:])
                wire = b''.join(event('response.output_text.delta', output_index=0,
                                      content_index=0, item_id='msg_test', delta=s) for s in chunks)
                wire += event('response.completed', response=result)
        else:
            kind, wire = 'application/json', json.dumps(result).encode()
        self.send_response(200)
        if self.path.endswith('/compact'):
            wire = gzip.compress(wire)
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)

    def log_message(self, *args):
        pass


def send(proxy, text='继续', *, tool_output=None, compact=False, stream=False, key=None):
    turn = json.dumps(TURN)
    body = {'model': MODEL, 'stream': stream,
            'input': [{'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}],
            'client_metadata': {'x-codex-turn-metadata': turn}}
    if isinstance(tool_output, list):
        body['input'][:0] = [
            {'type': 'custom_tool_call', 'name': 'exec', 'call_id': 'call_test', 'input': 'example()'},
            {'type': 'custom_tool_call_output', 'call_id': 'call_test',
             'output': [{'type': 'input_text', 'text': part} for part in tool_output]},
        ]
    elif tool_output is not None:
        body['input'][:0] = [
            {'type': 'function_call', 'name': 'shell', 'call_id': 'call_test', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': 'call_test', 'output': tool_output},
        ]
    url = proxy + '/responses'
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + (key or cli.local_key()),
               'X-Codex-Turn-Metadata': turn}
    data = json.dumps(body).encode()
    if compact:
        url += '/compact'
        data = gzip.compress(data)
        headers['Content-Encoding'] = 'gzip'
    request = urllib.request.Request(url, data=data, headers=headers)
    with HTTP.open(request, timeout=10) as response:
        if stream:
            return [json.loads(line[5:]) for line in response if line.startswith(b'data: {')]
        return json.load(response)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {'HOME': str(self.home), 'PATH': str(self.home), 'CODEXMR_PREFIX': str(self.home / 'mr'),
               'CODEX_HOME': str(self.home / 'codex'), 'MODELROUTER_API_KEY': 'saved-fixture',
               'MAGPIE_CODEXMR_KEY': 'local-fixture'}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), Upstream))
        self.server.requests = []
        self.server.fail_first = False
        thread = threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f'http://127.0.0.1:{self.server.server_port}/v1'
        self.shared = state.load()
        self.providers = self.shared.config_dir / 'providers.json'
        data = json.loads(self.providers.read_text())
        data['providers'][0]['responses'] = self.origin
        self.providers.write_text(json.dumps(data))
        self.settings = self.shared.config_dir / 'settings.json'
        self.settings.write_text(json.dumps({'redactModelOff': True, 'redact': True}))

    @contextmanager
    def session(self, key=None):
        with state.session(key) as cfg:
            self.assertEqual(cfg.provider['responses'], self.origin)
            self.assertTrue(cfg.settings['redactModelOff'])
            with cli.session_proxy(cfg, CATALOG, initial_delay=.01) as proxy:
                yield proxy

    def assert_echo(self, reply, originals):
        # The proxy injects its hint as a separate developer item, so the
        # actual tool payload should survive byte-for-byte, including CRLF.
        texts = [part['text'] for part in reply['output'][0]['content']]
        self.assertTrue(texts == originals, 'Tool output changed during masking and restoration')

    def test_stream_retry_reuses_masked_payload_and_restores_split_placeholder_once(self):
        self.server.fail_first = True
        host = 'demo.aliyuncs.com'
        with self.session('private-fixture') as proxy:
            events = send(proxy, tool_output=host, stream=True)
        self.assertEqual(len(self.server.requests), 2)
        first, second = self.server.requests
        self.assertEqual(first[2], second[2])
        for path, headers, body in (first, second):
            self.assertEqual(path, '/v1/responses')
            self.assertEqual(headers['Authorization'], 'Bearer private-fixture')
            self.assertEqual(body['model'], 'gpt-5.5')
            self.assertNotIn(host, json.dumps(body))
            self.assertRegex(tool_texts(body)[0], ALIAS)
            self.assertEqual([item.get('role') or item['type'] for item in body['input']],
                             ['developer', 'function_call', 'function_call_output', 'user'])
        self.assertNotIn('discarded-tool', str(events))
        self.assertNotIn('credit_balance_exhausted', str(events))
        self.assertEqual(''.join(e['delta'] for e in events if e['type'] == 'response.output_text.delta'), host)
        done = [e['response'] for e in events if e['type'] == 'response.completed']
        self.assertEqual(len(done), 1)
        self.assert_echo(done[0], [host])
        log = self.home / '.local/state/codexmr/retry.jsonl'
        raw = log.read_text()
        self.assertNotRegex(raw, 'fixture|demo.aliyuncs.com|discarded-tool')
        records = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual([e['event'] for e in records], ['attempt', 'retry', 'attempt', 'complete'])
        self.assertEqual(records[1]['reason'], 'credit_balance_exhausted')

    def test_hint_precedes_parallel_tool_turn_and_leaves_continuations_untouched(self):
        prefix = {'role': 'system', 'content': 'original'}
        items = [prefix, {'role': 'user', 'content': 'run'}, {'type': 'reasoning', 'id': 'rs_1'},
                 {'type': 'function_call', 'call_id': 'a', 'arguments': '{}'},
                 {'type': 'custom_tool_call', 'call_id': 'b', 'input': 'exec'},
                 {'type': 'function_call_output', 'call_id': 'a', 'output': '{{HOST_ab12}}'},
                 {'type': 'custom_tool_call_output', 'call_id': 'b', 'output': 'result'}]
        for previous in (None, 'resp_1'):
            with self.subTest(previous=previous):
                payload = {'instructions': 'keep', 'input': items.copy(), 'previous_response_id': previous}
                _add_hint(payload)
                self.assertEqual(payload['instructions'], 'keep')
                if not previous:
                    self.assertEqual(payload['input'].pop(1)['role'], 'developer')
                self.assertEqual(payload['input'], items)

    def test_compressed_compaction_scrubs_metadata_and_blocked_excerpts(self):
        message = '内容安全检测不通过；命中内容：'
        detail = 'Canary "quoted" and trailing slash\\'
        log = json.dumps({'message': message + detail, 'request_id': 'keep'})
        original = json.dumps({'message': message + '[REDACTED]', 'request_id': 'keep'})
        for key in (None, 'private-fixture'):
            with self.subTest(private=bool(key)), self.session(key) as proxy:
                reply = send(proxy, message + detail, tool_output=log, compact=True)
                path, headers, body = self.server.requests[-1]
                self.assertEqual(path, '/v1/responses/compact')
                self.assertEqual(headers['Authorization'], 'Bearer ' + (key or 'saved-fixture'))
                self.assertNotIn('Canary', json.dumps(body))
                self.assertNotIn(REMOTE, json.dumps(body))
                self.assertNotIn(REMOTE, str(headers))
                turn = json.loads(body['client_metadata']['x-codex-turn-metadata'])
                self.assertEqual(turn, {'turn_id': 'test-turn', 'workspaces': {'test': {'keep': 1}}})
                self.assertEqual(json.loads(tool_texts(body)[0]), json.loads(original))
                self.assert_echo(reply, [original])

    def test_zstd_requests_are_filtered_and_malformed_frames_do_not_reach_provider(self):
        data = json.dumps({'model': MODEL, 'input': 'demo.aliyuncs.com'}).encode()
        headers = {'Authorization': 'Bearer ' + cli.local_key(), 'Content-Type': 'application/json',
                   'Content-Encoding': 'zstd'}
        with self.session() as proxy:
            endpoint = proxy + '/responses'
            request = urllib.request.Request(endpoint, data=zstd.compress(data), headers=headers)
            with HTTP.open(request, timeout=5) as reply:
                self.assertEqual(json.load(reply)['status'], 'completed')
            request = urllib.request.Request(endpoint, data=b'not-zstd', headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as error:
                HTTP.open(request, timeout=5)
            error.exception.close()
            self.assertEqual(error.exception.code, 400)
        self.assertEqual(len(self.server.requests), 1)
        _, sent, body = self.server.requests[0]
        self.assertNotIn('Content-Encoding', sent)
        self.assertNotIn('demo.aliyuncs.com', str(body))
        self.assertRegex(str(body['input']), ALIAS)

    def test_resumed_logs_discard_only_blocked_excerpts_before_masking(self):
        error = {'routify_response': {'status': 400, 'success': False, 'error_message': 'MTEE_CONTENT_BLOCKED',
                                      'trace_id': 'trace-1', 'request_id': 'request-1'},
                 'message': '内容安全检测不通过，请检查您的请求；命中内容：Canary'}
        line = 'crit_err: ' + repr({'message': 'http_400: ' + json.dumps(error, ensure_ascii=False)})
        log = '\r\n'.join([line] * 5 + ['demo.aliyuncs.com', 'next line'])
        parts = [log, json.dumps(error), json.dumps({'output': log}),
                 'MTEE_CONTENT_BLOCKED 命中内容: Canary\r\nnext',
                 'data: {"message":"内容安全检测不通过；命中内容：Canary',
                 '搜索命中内容：ordinary', 'MTEE_CONTENT_BLOCKED\n搜索命中内容：ordinary']
        with self.session('private-fixture') as proxy:
            for output in (log, parts):
                with self.subTest(multipart=isinstance(output, list)):
                    reply = send(proxy, tool_output=output)
                    history = json.dumps(self.server.requests[-1][2]['input'])
                    self.assertNotIn('Canary', history)
                    self.assertNotIn('demo.aliyuncs.com', history)
                    for marker in ('trace-1', 'request-1', 'MTEE_CONTENT_BLOCKED'):
                        self.assertIn(marker, history)
                    expected = output if isinstance(output, list) else [output]
                    self.assert_echo(reply, [s.replace('Canary', '[REDACTED]') for s in expected])

    def test_parallel_providers_share_custom_rules_without_sharing_keys(self):
        saved = self.providers.read_bytes()
        settings = json.loads(self.settings.read_text())
        settings['redactRules'] = [{'kind': 'CUSTOM_TEST', 'regex': 'mask-me-123'}]
        self.settings.write_text(json.dumps(settings))
        rules = self.settings.read_bytes()
        text = 'pre_QoDeRwOrKpost mask-me-123 u.aliyuncs.com'
        with self.session('one-fixture') as first, self.session('two-fixture') as second:
            self.assertNotEqual(first, second)
            with ThreadPoolExecutor(2) as pool:
                replies = [pool.submit(send, proxy, tag + ' ' + text, tool_output=text)
                           for tag, proxy in [('one', first), ('two', second)]]
                for reply in replies:
                    self.assert_echo(reply.result(), [text])
        self.assertEqual(self.providers.read_bytes(), saved)
        self.assertEqual(self.settings.read_bytes(), rules)
        self.assertEqual(len(self.server.requests), 2)
        for _, headers, body in self.server.requests:
            user = next(item for item in body['input'] if item.get('role') == 'user')
            masked = user['content'][0]['text']
            self.assertEqual(headers['Authorization'], 'Bearer ' + masked.split()[0] + '-fixture')
            self.assertIn('{{CUSTOM_TEST_', masked)
            self.assertNotIn('qoder', str(body).lower())
            self.assertNotIn('mask-me-123', str(body))
            self.assertIn('u.aliyuncs.com', masked)

    def test_local_credentials_and_catalog_do_not_reach_provider(self):
        with self.session() as proxy:
            with self.assertRaises(urllib.error.HTTPError) as denied:
                send(proxy, key='untrusted')
            denied.exception.close()
            self.assertIn(denied.exception.code, (401, 403))
            with self.assertRaises(urllib.error.HTTPError) as denied:
                HTTP.open(proxy + '/codex/models', timeout=5)
            denied.exception.close()
            self.assertEqual(denied.exception.code, 401)
            request = urllib.request.Request(proxy + '/codex/models?client_version=0.1',
                                             headers={'Authorization': 'Bearer ' + cli.local_key()})
            with HTTP.open(request, timeout=5) as response:
                self.assertEqual(json.load(response), CATALOG)
        self.assertEqual(self.server.requests, [])

    def test_worker_error_never_falls_back_to_unmasked_requests(self):
        with self.session() as proxy, patch('codexmr.filter.Engine.mask', side_effect=OSError):
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                send(proxy, tool_output='demo.aliyuncs.com')
            rejected.exception.close()
            self.assertEqual(rejected.exception.code, 503)
        self.assertEqual(self.server.requests, [])

    def test_explicit_opt_out_skips_worker_but_scrubs_repository_metadata(self):
        self.settings.write_text(json.dumps({'redactModelOff': True, 'redact': False}))
        with patch('codexmr.filter.Engine') as engine, self.session() as proxy:
            self.assert_echo(send(proxy, tool_output='demo.aliyuncs.com'), ['demo.aliyuncs.com'])
            engine.assert_not_called()
        _, headers, body = self.server.requests[0]
        self.assertNotIn(REMOTE, str(headers))
        self.assertNotIn(REMOTE, str(body))
        self.assertEqual(tool_texts(body), ['demo.aliyuncs.com'])

    def test_launch_routes_a_global_client_without_persisting_session_credentials(self):
        # An executable PATH fixture exercises the command line, environment,
        # catalog discovery and local API together without invoking real Codex.
        binary = self.home / 'bin' / 'codex'
        binary.parent.mkdir()
        os.environ['PATH'] = str(binary.parent)
        binary.write_text(f'#!{sys.executable}\n' + """
import json, os, sys, tomllib, urllib.request
from pathlib import Path
assert 'MODELROUTER_API_KEY' not in os.environ
assert 'private-fixture' not in str(sys.argv) and 'private-fixture' not in os.environ.values()
if sys.argv[1:] == ['debug', 'models', '--bundled']:
    print(json.dumps({'models': [{'slug': 'gpt-5.5', 'visibility': 'list'}]}))
    sys.exit(0)
assert sys.argv[-2:] == ['exec', 'test']
config = tomllib.loads('\\n'.join(s for flag, s in zip(sys.argv, sys.argv[1:]) if flag == '-c'))
url = config['model_providers']['magpie_mr']['base_url']
assert url.startswith('http://127.0.0.1:')
catalog = json.loads(Path(config['model_catalog_json']).read_text())
assert 'codex-upstream/gpt-5.5' in [m['slug'] for m in catalog['models']]
body = {'model': 'codex-upstream/gpt-5.5', 'input': 'demo.aliyuncs.com', 'stream': False}
headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['MAGPIE_CODEXMR_KEY']}
req = urllib.request.Request(url + '/responses', data=json.dumps(body).encode(), headers=headers)
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as resp:
    assert json.load(resp)['status'] == 'completed'
sys.exit(17)
""")
        binary.chmod(0o700)
        saved = self.providers.read_bytes()
        self.assertEqual(cli.launch(['--key=private-fixture', 'exec', 'test']), 17)
        self.assertEqual(self.providers.read_bytes(), saved)
        self.assertEqual(len(self.server.requests), 1)
        path, headers, body = self.server.requests[0]
        self.assertEqual(path, '/v1/responses')
        self.assertEqual(headers['Authorization'], 'Bearer private-fixture')
        self.assertNotIn('demo.aliyuncs.com', str(body))
        self.assertRegex(str(body['input']), ALIAS)

    def test_resumed_multipart_output_and_clipped_hosts(self):
        fragment = 'sample.alibaba-inc.c'
        log = "allowlist host(s) ['" + fragment + '\r\nnext'
        untouched = ['sample.alibaba-inc.news', 'app.aliyuncs.config']
        parts = ['Script completed\nOutput:\n', log, json.dumps({'output': log}), *untouched]
        with self.session('private-fixture') as proxy:
            reply = send(proxy, tool_output=parts)
            masked = tool_texts(self.server.requests[-1][2])
            self.assertNotIn(fragment, ''.join(masked))
            self.assertRegex(masked[1], ALIAS)
            self.assertEqual(json.loads(masked[2])['output'], masked[1])
            self.assert_echo(reply, parts)
            # Matching a clipped suffix once must not turn it into a learned secret.
            other = 'worker.alipay.co'
            send(proxy, other)
            self.assertNotIn(other, str(self.server.requests[-1][2]))
            send(proxy, other + '.uk')
            self.assertIn(other + '.uk', str(self.server.requests[-1][2]))

    def test_bundled_words_clipped_hosts_and_exceptions_round_trip(self):
        words = json.loads((state.ASSETS / 'wordlist.json').read_text())
        clipped = {'sample.alibaba-inc.c', 'sample.alibaba-inc.co', 'sample.aliyuncs.ne', 'amf.thedevlabel.sit'}
        for word in words['active']:
            host, _, suffix = word.rpartition('.')
            if '/' not in host and suffix.lower() in {'com', 'net', 'org', 'cn', 'site'}:
                clipped.update(host + '.' + suffix[:i] for i in range(1, len(suffix)))
        probes = words['active'] + sorted(clipped)
        with self.session() as proxy:
            for start in range(0, len(probes), 250):
                group = probes[start:start + 250]
                original = '\r\n'.join(group)
                reply = send(proxy, tool_output=original)
                masked = tool_texts(self.server.requests[-1][2])[0]
                lines = masked.splitlines()
                self.assertEqual(len(lines), len(group))
                self.assertTrue(all(map(ALIAS.fullmatch, lines)), f'Unmasked entry in batch {start}')
                self.assert_echo(reply, [original])
            allowed = '\n'.join(words['removed'])
            send(proxy, tool_output=allowed)
            self.assertEqual(tool_texts(self.server.requests[-1][2]), [allowed])
