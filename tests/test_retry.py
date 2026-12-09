import asyncio
import gzip
import json
import time
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from aiohttp import ClientSession, web

from codexmr.retry import _retry_after, retry_proxy


CREDIT = {'code': 'credit_balance_exhausted', 'message': 'out of credit'}
DONE = b'data: {"type":"response.completed","response":{"id":"ok","status":"completed"}}\n\n'


@asynccontextmanager
async def local_magpie(handler, **timing):
    app = web.Application()
    app.router.add_route('*', '/v1/{rest:.*}', handler)
    runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        port = runner.addresses[0][1]
        with retry_proxy(f'http://127.0.0.1:{port}/v1', initial_delay=.001, max_delay=.004, **timing) as proxy:
            async with ClientSession() as client:
                yield client, proxy
    finally:
        await runner.cleanup()


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_synced_catalog_for_current_global_codex(self):
        hits = []
        catalog = {'models': [{'slug': 'codex-upstream/latest', 'supported_reasoning_levels': [{'effort': 'ultra'}]}]}

        async def gateway(request):
            hits.append(request.path)
            return web.json_response({'raw': True})

        async with local_magpie(gateway, catalog=catalog) as (client, proxy):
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
        async with local_magpie(gateway) as (client, proxy):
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

        async with local_magpie(gateway) as (client, proxy):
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

        async with local_magpie(gateway, heartbeat=.04) as (client, proxy):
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

        async with local_magpie(gateway, heartbeat=.03) as (client, proxy):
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

        async with local_magpie(gateway, heartbeat=.02) as (client, proxy):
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
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async with local_magpie(gateway, heartbeat=.02) as (client, proxy):
            reply = await client.post(proxy + '/responses', json={'stream': True})
            await asyncio.wait_for(entered.wait(), 1)
            await reply.content.readuntil(b'\n\n')
            reply.close()
            await asyncio.wait_for(cancelled.wait(), 1)
        self.assertEqual(calls, 1)

    async def test_disconnect_during_backoff_stops_further_requests(self):
        calls = 0

        async def gateway(request):
            nonlocal calls
            calls += 1
            return web.json_response({'error': CREDIT}, status=429, headers={'Retry-After': '1'})

        async with local_magpie(gateway, heartbeat=.02) as (client, proxy):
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

        async with local_magpie(gateway) as (client, proxy):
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

        async with local_magpie(gateway) as (client, proxy):
            async with client.post(proxy + '/responses', data=gzip.compress(b'{"input":"test"}'),
                                   headers={'Content-Encoding': 'gzip', 'Content-Type': 'application/json'}) as reply:
                self.assertEqual(await reply.json(), {'received': True})
                self.assertEqual(reply.headers.getall('X-Repeat'), ['first', 'second'])
