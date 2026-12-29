import asyncio
import gzip
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

from aiohttp import ClientSession, web

from codexmr.retry import _retry_after, retry_log_path, retry_proxy


CREDIT = {'code': 'credit_balance_exhausted', 'message': 'out of credit'}
DONE = b'data: {"type":"response.completed","response":{"id":"ok","status":"completed"}}\n\n'


@asynccontextmanager
async def local_upstream(handler, **timing):
    app = web.Application()
    app.router.add_route('*', '/v1/{rest:.*}', handler)
    runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        port = runner.addresses[0][1]
        options = dict(initial_delay=.001, max_delay=.004) | timing
        with retry_proxy(f'http://127.0.0.1:{port}/v1', **options) as proxy:
            async with ClientSession() as client:
                yield client, proxy
    finally:
        await runner.cleanup()


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_total_deadline_covers_silent_headers_and_active_sse_on_one_connection(self):
        attempts = []
        stopped = set()
        log = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'retry.jsonl'

        async def gateway(request):
            attempts.append(await request.read())
            number = len(attempts)
            if number >= 3:
                await asyncio.sleep(.04)
                return web.Response(body=DONE, content_type='text/event-stream')
            try:
                if number == 1:
                    await asyncio.Future()
                stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
                await stream.prepare(request)
                await stream.write(b'data: {"type":"response.output_item.done","item":{"id":"discard"}}\n\n')
                while True:
                    await asyncio.sleep(.01)
                    await stream.write(b'data: {"type":"response.output_text.delta","delta":"discard"}\n\n')
            finally:
                stopped.add(number)

        with (patch.dict(os.environ, CODEXMR_ATTEMPT_TIMEOUT='.16'),
              patch('codexmr.retry._PROGRESS_INTERVAL', .04),
              self.assertLogs('codexmr.retry', level='WARNING')):
            async with asyncio.timeout(3), local_upstream(gateway, heartbeat=.02, retry_log=log) as (client, proxy):
                async with client.post(proxy + '/responses?token=private-url', json={'stream': True, 'input': 'secret'},
                                       headers={'Authorization': 'Bearer private-key'}) as reply:
                    first = await reply.content.readuntil(b'\n\n')
                    self.assertIn(b'codexmr.keepalive', first)
                    body = first + await reply.read()
        self.assertEqual(stopped, {1, 2})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(attempts)), 1)
        self.assertGreater(body.count(b'codexmr.keepalive'), 2)
        self.assertNotIn(b'discard', body)
        self.assertEqual(body.count(DONE), 1)
        self.assertTrue(body.endswith(DONE))
        raw = log.read_text()
        self.assertNotRegex(raw, 'secret|private-|discard|Authorization')
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        records = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(len({e['request'] for e in records}), 1)
        retries = [e for e in records if e['event'] == 'retry']
        self.assertEqual([(e['attempt'], e['reason'], e['phase']) for e in retries],
                         [(1, 'attempt_timeout', 'headers'), (2, 'attempt_timeout', 'sse')])
        self.assertTrue(all(.14 <= e['attempt_s'] < 1 for e in retries))
        phases = {e['phase'] for e in records if e['event'] == 'waiting'}
        self.assertTrue({'headers', 'sse'} <= phases)
        self.assertEqual(records[-1]['event'], 'complete')
        self.assertEqual(records[-1]['attempt'], 3)

    async def test_incomplete_compaction_body_times_out_without_sse(self):
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                stream = web.StreamResponse(headers={'Content-Type': 'application/json'})
                await stream.prepare(request)
                await stream.write(b'{"id":"discard')
                await asyncio.Future()
            return web.json_response({'id': 'final'})

        with self.assertLogs('codexmr.retry', level='WARNING'):
            async with asyncio.timeout(3), local_upstream(gateway, attempt_timeout=.12, heartbeat=.02) as (client, proxy):
                async with client.post(proxy + '/responses/compact', json={}) as reply:
                    self.assertEqual(await reply.json(), {'id': 'final'})
        self.assertEqual(calls, 2)

    async def test_heartbeat_does_not_commit_turn_state_from_timed_out_attempt(self):
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream',
                                                 'X-Codex-Turn-State': 'stale' if calls == 1 else 'final'})
            await stream.prepare(request)
            if calls == 1:
                await asyncio.Future()
            await stream.write(DONE)
            return stream

        with self.assertLogs('codexmr.retry', level='WARNING'):
            async with asyncio.timeout(3), local_upstream(gateway, attempt_timeout=.15, heartbeat=.04) as (client, proxy):
                async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                    self.assertNotIn('X-Codex-Turn-State', reply.headers)
                    body = await reply.read()
        self.assertNotIn(b'stale', body)
        self.assertIn(b'"x-codex-turn-state": "final"', body)
        self.assertTrue(body.endswith(DONE))
        self.assertEqual(calls, 2)

    async def test_defaults_fixed_interval_and_terminal_400(self):
        log = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'retry.jsonl'
        statuses = iter([408, 429, 500, 400])

        async def gateway(request):
            return web.json_response({'error': {'code': 'invalid_request_error'}}, status=next(statuses))

        with patch.dict(os.environ, clear=True), self.assertLogs('codexmr.retry', level='WARNING'):
            async with asyncio.timeout(7), local_upstream(gateway, initial_delay=None, max_delay=None,
                                                       retry_log=log) as (client, proxy):
                async with client.post(proxy + '/responses', json={}) as reply:
                    self.assertEqual(reply.status, 400)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([e['timeout_s'] for e in records if e['event'] == 'attempt'], [900] * 4)
        self.assertEqual([e['wait_s'] for e in records if e['event'] == 'retry'], [1] * 3)
        self.assertEqual(records[-1]['event'], 'terminal_error')

    async def test_empty_stream_and_transient_error_discarded_before_completion(self):
        frames = iter([b'', b': keepalive\n\n',
                       b'data: {"type":"response.failed","response":{"error":{"code":"server_error"}}}\n\n',
                       DONE])

        async def gateway(request):
            return web.Response(body=next(frames), content_type='text/event-stream')

        with self.assertLogs('codexmr.retry', level='WARNING'):
            async with asyncio.timeout(3), local_upstream(gateway) as (client, proxy):
                async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                    self.assertEqual(await reply.read(), DONE)

    def test_retry_configuration_rejects_unbounded_or_invalid_values(self):
        for name in ('CODEXMR_ATTEMPT_TIMEOUT', 'CODEXMR_RETRY_INTERVAL'):
            for bad in ('0', '-1', 'nan', 'inf', 'invalid'):
                with self.subTest(name=name, bad=bad), patch.dict(os.environ, {name: bad}):
                    with self.assertRaisesRegex(ValueError, name), retry_proxy('http://127.0.0.1/v1'):
                        self.fail('invalid value started a proxy')
        self.assertIsNone(retry_log_path({'CODEXMR_RETRY_LOG': '0'}))
        self.assertEqual(retry_log_path({'XDG_STATE_HOME': '/tmp/fixture'}), Path('/tmp/fixture/codexmr/retry.jsonl'))
        self.assertEqual(_retry_after('9' * 400), 0)

    async def test_content_block_cannot_retry_a_quoted_credit_error(self):
        blocked = {'routify_response': {'status': 400, 'success': False,
                                        'error_message': 'MTEE_CONTENT_BLOCKED'},
                   'message': '内容安全检测不通过；命中内容：upstream: ' + json.dumps(CREDIT)}
        calls = []

        async def gateway(request):
            status = int(request.query['status'])
            calls.append(status)
            if calls.count(status) > 1:
                return web.Response(status=409)
            return web.json_response(blocked, status=status)

        async with local_upstream(gateway) as (client, proxy):
            for status in (400, 429, 503):
                async with client.post(proxy + f'/responses?status={status}', json={'input': 'test'}) as reply:
                    self.assertEqual(reply.status, status)
                    self.assertEqual(await reply.json(), blocked)
        self.assertEqual(calls, [400, 429, 503])

    async def test_unwritable_log_does_not_block_retry_and_cancel_during_backoff(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        attempts = []

        async def gateway(request):
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                await asyncio.Future()
            return web.Response(status=503)

        with (patch.dict(os.environ, CODEXMR_RETRY_INTERVAL='.18'),
              self.assertLogs('codexmr.retry', level='WARNING')):
            async with asyncio.timeout(3), local_upstream(gateway, retry_log=folder, attempt_timeout=.1,
                                                       initial_delay=None, max_delay=None, heartbeat=.02) as (client, proxy):
                reply = await client.post(proxy + '/responses', json={'stream': True})
                while len(attempts) < 2:
                    await reply.content.readuntil(b'\n\n')
                reply.close()
                await asyncio.sleep(.25)
        self.assertEqual(len(attempts), 2)
        self.assertGreaterEqual(attempts[1] - attempts[0], .25)

    async def test_gateway_http_outage_retries_only_model_requests(self):
        bodies = []

        async def gateway(request):
            if request.method == 'GET':
                return web.Response(status=502)
            bodies.append(await request.read())
            if len(bodies) <= 9:
                return web.Response(status=(502, 503, 504)[len(bodies) % 3])
            return web.Response(body=DONE, content_type='text/event-stream')

        with self.assertLogs('codexmr.retry', level='WARNING'):
            async with local_upstream(gateway) as (client, proxy):
                async with client.get(proxy + '/models') as reply:
                    self.assertEqual(reply.status, 502)
                async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                    self.assertEqual(await asyncio.wait_for(reply.read(), 2), DONE)
        self.assertEqual(len(bodies), 10)
        self.assertEqual(len(set(bodies)), 1)

    async def test_disconnect_midstream_discards_attempt_and_reconnects(self):
        attempts = []

        async def gateway(request):
            attempts.append(await request.read())
            stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
            await stream.prepare(request)
            if len(attempts) == 1:
                await stream.write(b'data: {"type":"response.output_item.done","item":{"id":"discard"}}\n\n')
                request.transport.close()
            else:
                await stream.write(DONE)
            return stream

        with self.assertLogs('codexmr.retry', level='WARNING'):
            async with local_upstream(gateway) as (client, proxy):
                async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                    self.assertEqual(await asyncio.wait_for(reply.read(), 2), DONE)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])

    async def test_clean_eof_before_terminal_event_discards_partial_tool_call(self):
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            partial = b'data: {"type":"response.output_item.done","item":{"id":"discard"}}\n\n'
            return web.Response(body=partial if calls == 1 else DONE, content_type='text/event-stream')

        with self.assertLogs('codexmr.retry', level='WARNING'):
            async with local_upstream(gateway) as (client, proxy):
                async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                    self.assertEqual(await asyncio.wait_for(reply.read(), 2), DONE)
        self.assertEqual(calls, 2)

    async def test_synced_catalog_for_current_global_codex(self):
        hits = []
        catalog = {'models': [{'slug': 'codex-upstream/latest', 'supported_reasoning_levels': [{'effort': 'ultra'}]}]}

        async def gateway(request):
            hits.append(request.path)
            return web.json_response({'raw': True})

        async with local_upstream(gateway, catalog=catalog) as (client, proxy):
            async with client.get(proxy + '/codex/models?client_version=0.175.0') as reply:
                self.assertEqual(await reply.json(), catalog)
            async with client.get(proxy + '/models') as reply:
                self.assertEqual(await reply.json(), {'raw': True})
        self.assertEqual(hits, ['/v1/models'])

    async def test_codes_and_exact_request_replay(self):
        calls = []

        async def gateway(request):
            calls.append((request.method, request.raw_path, request.headers.get('Authorization'),
                          request.headers.get('X-Remove'), request.headers.get('OpenAI-Beta'), await request.read()))
            if len(calls) < 25:
                return web.json_response({'error': CREDIT}, status=402)
            if len(calls) == 25:
                return web.json_response({'error': {'message': 'Codex upstream: ' + json.dumps(CREDIT)}}, status=429)
            if len(calls) == 26:
                return web.json_response({'object': 'response', 'status': 'failed', 'error': CREDIT})
            response = web.json_response({'object': 'response', 'status': 'completed'}, status=201)
            response.headers['X-Delivered'] = 'yes'
            response.headers['Connection'] = 'X-Remove'
            response.headers['X-Remove'] = 'ignored'
            return response

        body = b'{"input":"request"}'
        async with local_upstream(gateway) as (client, proxy):
            async with client.post(proxy + '/responses/compact?x=%2F&x=2', data=body,
                                   headers={'Authorization': 'Bearer fixture', 'Connection': 'X-Remove',
                                            'X-Remove': 'ignored', 'OpenAI-Beta': 'flag'}) as reply:
                self.assertEqual(reply.status, 201)
                self.assertEqual((await reply.json())['status'], 'completed')
                self.assertEqual(reply.headers['X-Delivered'], 'yes')
                self.assertNotIn('X-Remove', reply.headers)
        self.assertEqual(len(calls), 27)
        self.assertEqual(len(set(calls)), 1)
        self.assertEqual(calls[0][0], 'POST')
        self.assertTrue(calls[0][1].startswith('/v1/responses/compact?x='))
        self.assertEqual(calls[0][2:], ('Bearer fixture', None, 'flag', body))

    async def test_late_sse_failure_discards_tool_calls_and_model_output(self):
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
            await stream.prepare(request)
            # Deliberately split CRLF and frame boundaries between writes.
            if calls in (1, 2):
                await stream.write(b'data: {"type":"response.output_item.done","item":{"id":"discarded-tool"}}\r')
                await stream.write(b'\n\r\n')
                if calls == 1:
                    await stream.write(b'event: response.failed\r\ndata: {"response":\r\ndata: {"error":')
                    await stream.write(json.dumps(CREDIT).encode() + b'}}\r\n\r\n')
                else:
                    await stream.write(b'data: {"type":"error","code":"credit_balance_exhausted"}\n\n')
                return stream
            await stream.write(b'data: {"type":"response.output_text.delta","delta":"credit_balance_exhausted"}\n\n')
            await stream.write(b'data: {"type":"response.output_item.done","item":{"id":"deliver-once"}}\n\n')
            await stream.write(DONE)
            return stream

        async with local_upstream(gateway) as (client, proxy):
            async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                body = await reply.read()
        self.assertEqual(calls, 3)
        self.assertNotIn(b'discarded-tool', body)
        self.assertEqual(body.count(b'deliver-once'), 1)
        self.assertIn(b'credit_balance_exhausted', body)
        self.assertTrue(body.endswith(DONE))

    async def test_wait_sends_cancellable_events_and_observes_retry_after(self):
        times = []

        async def gateway(request):
            times.append(time.monotonic())
            if len(times) == 1:
                return web.json_response({'error': CREDIT}, status=402, headers={'Retry-After': '1'})
            return web.Response(body=DONE, content_type='text/event-stream', headers={'OpenAI-Model': 'mock'})

        async with local_upstream(gateway, heartbeat=.04) as (client, proxy):
            async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                body = await asyncio.wait_for(reply.content.readuntil(b'\n\n'), .45)
                self.assertIn(b'codexmr.keepalive', body)
                self.assertEqual(len(times), 1)
                body += await asyncio.wait_for(reply.read(), 3)
        self.assertGreaterEqual(times[1] - times[0], .99)
        self.assertTrue(body.endswith(DONE))
        self.assertIn(b'openai-model', body)
        self.assertGreater(body.count(b'codexmr.keepalive'), 2)
        self.assertGreater(_retry_after(format_datetime(datetime.now(timezone.utc) + timedelta(days=1))), 86395)

    async def test_slow_stream_keeps_upstream_headers(self):
        async def gateway(request):
            response = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'X-Request-Id': 'fixture'})
            await response.prepare(request)
            await asyncio.sleep(.12)
            await response.write(DONE)
            return response

        async with local_upstream(gateway, heartbeat=.03) as (client, proxy):
            async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                self.assertEqual(reply.headers['X-Request-Id'], 'fixture')
                self.assertIn(b'codexmr.keepalive', await reply.read())

    async def test_other_failure_after_heartbeat_preserves_code_and_message(self):
        attempts = 0
        terminal_error = {'code': 'invalid_api_key', 'message': 'fixture message'}

        async def gateway(request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return web.json_response({'error': CREDIT}, status=429)
            await asyncio.sleep(.1)
            return web.json_response({'error': terminal_error}, status=401)

        async with local_upstream(gateway, heartbeat=.02) as (client, proxy):
            async with client.post(proxy + '/responses', json={'stream': True}) as reply:
                body = await reply.read()
                last = body.strip().split(b'\n\n')[-1]
                event = json.loads(last.removeprefix(b'data: '))
                self.assertEqual(event['type'], 'response.failed')
                self.assertEqual(event['response']['error'], terminal_error)
        self.assertEqual(attempts, 2)

    async def test_disconnect_while_upstream_active_cancels_request(self):
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        log = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'retry.jsonl'
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async with local_upstream(gateway, heartbeat=.02, retry_log=log) as (client, proxy):
            reply = await client.post(proxy + '/responses', json={'stream': True})
            await asyncio.wait_for(entered.wait(), 1)
            await reply.content.readuntil(b'\n\n')
            reply.close()
            await asyncio.wait_for(cancelled.wait(), 1)
        self.assertEqual(calls, 1)
        self.assertEqual(json.loads(log.read_text().splitlines()[-1])['event'], 'cancelled')

    async def test_disconnect_during_backoff_stops_further_requests(self):
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            return web.json_response({'error': CREDIT}, status=429, headers={'Retry-After': '1'})

        async with local_upstream(gateway, heartbeat=.02) as (client, proxy):
            reply = await client.post(proxy + '/responses', json={'stream': True})
            await reply.content.readuntil(b'\n\n')
            reply.close()
            await asyncio.sleep(1.1)
        self.assertEqual(calls, 1)

    async def test_other_errors_pass_through_and_text_is_not_a_trigger(self):
        cases = [(401, {'error': {'code': 'wrong_key', 'message': 'credit_balance_exhausted'}}),
                 (429, {'error': {'type': 'rate_limit_error'}}),
                 (200, {'type': 'response.completed', 'response': {'output': [{'code': 'credit_balance_exhausted'}]}})]
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            status, data = cases[int(request.match_info['rest'])]
            return web.json_response(data, status=status)

        async with local_upstream(gateway) as (client, proxy):
            for i, (status, data) in enumerate(cases):
                async with client.get(proxy + '/' + str(i)) as reply:
                    self.assertEqual(reply.status, status)
                    self.assertEqual(await reply.json(), data)
        self.assertEqual(calls, len(cases))

    async def test_compressed_body_and_repeated_headers(self):
        async def gateway(request):
            self.assertEqual(await request.json(), {'input': 'test'})
            response = web.json_response({'received': True})
            response.headers.add('X-Repeat', 'first')
            response.headers.add('X-Repeat', 'second')
            return response

        async with local_upstream(gateway) as (client, proxy):
            async with client.post(proxy + '/responses', data=gzip.compress(b'{"input":"test"}'),
                                   headers={'Content-Encoding': 'gzip', 'Content-Type': 'application/json'}) as reply:
                self.assertEqual(await reply.json(), {'received': True})
                self.assertEqual(reply.headers.getall('X-Repeat'), ['first', 'second'])
