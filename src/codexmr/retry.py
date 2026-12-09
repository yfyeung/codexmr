"""Replay an individual Magpie request when the upstream reports exhausted credit."""

import asyncio
import json
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from tempfile import SpooledTemporaryFile

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, web
from multidict import CIMultiDict
from yarl import URL


_CREDIT = 'credit_balance_exhausted'
# Codex waits for a complete EventSource event. A comment alone doesn't reset its timer.
_HEARTBEAT = b'data: {"type":"codexmr.keepalive"}\n\n'
_CHUNK = 64 * 1024
_HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
                'proxy-connection', 'te', 'trailer', 'transfer-encoding', 'upgrade'}


def _headers(headers, *omit):
    hop = _HOP_HEADERS.union(omit)
    for value in headers.getall('Connection', []):
        hop.update(part.strip().lower() for part in value.split(','))
    return CIMultiDict((name, value) for name, value in headers.items() if name.lower() not in hop)


def _json(data):
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def _credit_error(error, *, wrapped=True):
    if error == _CREDIT:
        return True
    if not isinstance(error, dict):
        return False
    if error.get('code') == _CREDIT or error.get('type') == _CREDIT:
        return True
    # Magpie can put the upstream JSON envelope at the end of its error message.
    message = error.get('message')
    if wrapped and isinstance(message, str) and _CREDIT in message:
        _, marker, inner = message.rpartition('upstream: ')
        nested = _json(inner if marker else message)
        if isinstance(nested, dict):
            return _credit_error(nested.get('error', nested), wrapped=False)
    return False


def _credit_failure(data, *, http_error=False, event=''):
    if not isinstance(data, dict):
        return False
    kind = data.get('type') or event
    failed = http_error or kind in ('error', 'response.failed') or data.get('status') == 'failed'
    error_envelope = not kind and not data.get('status') and 'error' in data
    if not (failed or error_envelope):
        return False
    response = data.get('response')
    if kind == 'response.failed' and isinstance(response, dict) and _credit_error(response.get('error')):
        return True
    return _credit_error(data.get('error')) or _credit_error(data)


def _retry_after(raw):
    if raw:
        try:
            if raw.strip().isdigit():
                return float(raw)
            return max(0, parsedate_to_datetime(raw).timestamp() - time.time())
        except (ValueError, OverflowError, TypeError):
            pass
    return 0


async def _frames(content):
    """Normalize SSE line endings across network chunks, including a split CRLF."""
    frame = bytearray()
    trailing_cr = False
    async for chunk in content.iter_chunked(_CHUNK):
        if trailing_cr:
            chunk = b'\r' + chunk
        trailing_cr = chunk.endswith(b'\r')
        if trailing_cr:
            chunk = chunk[:-1]
        chunk = chunk.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        offset = max(0, len(frame) - 1)
        frame.extend(chunk)
        end = frame.find(b'\n\n', offset)
        start = 0
        while end >= 0:
            yield bytes(frame[start:end]) + b'\n\n'
            start = end + 2
            end = frame.find(b'\n\n', start)
        del frame[:start]
    if trailing_cr:
        frame.extend(b'\n')
    if frame:
        yield bytes(frame)


def _event(frame):
    parts = []
    event = ''
    for line in frame.split(b'\n'):
        field, _, value = line.partition(b':')
        if field == b'event':
            event = value.strip().decode('ascii', 'replace')
        elif field == b'data':
            parts.append(value.removeprefix(b' '))
    payload = b'\n'.join(parts)
    if payload.strip() == b'[DONE]':
        return '[DONE]', None
    data = _json(payload)
    if isinstance(data, dict):
        event = data.get('type') or event
    return event, data


async def _collect(upstream, output):
    """Keep the attempt private until its terminal event, even after tool-call deltas."""
    if upstream.content_type == 'text/event-stream':
        async for frame in _frames(upstream.content):
            event, data = _event(frame)
            if _credit_failure(data, http_error=upstream.status >= 400, event=event):
                return True
            output.write(frame)
            if event in ('response.completed', 'response.incomplete', 'response.failed', 'error', '[DONE]'):
                break
        return False
    if (upstream.status >= 400 or upstream.content_type.endswith('json')):
        body = await upstream.read()
        if _credit_failure(_json(body), http_error=upstream.status >= 400):
            return True
        output.write(body)
    else:
        async for chunk in upstream.content.iter_chunked(_CHUNK):
            output.write(chunk)
    return False


async def _attempts(session, method, url, headers, body, output, stream_headers, initial_delay, max_delay):
    delay = initial_delay
    while True:
        output.seek(0)
        output.truncate()
        async with session.request(method, url, headers=headers, data=body, allow_redirects=False) as upstream:
            response_headers = _headers(upstream.headers, 'content-length', 'content-encoding')
            if method == 'HEAD' or upstream.status == 304:
                response_headers = _headers(upstream.headers)
            if upstream.status == 200 and upstream.content_type == 'text/event-stream':
                stream_headers.update(response_headers)
            if not await _collect(upstream, output):
                # The client reads decompressed bytes. aiohttp sets the outgoing framing.
                return upstream.status, response_headers
            stream_headers.clear()
            wait = max(delay, _retry_after(upstream.headers.get('Retry-After')))
        await asyncio.sleep(wait)
        delay = min(delay * 2, max_delay)


def _event_bytes(data):
    return b'data: ' + json.dumps(data, ensure_ascii=False).encode() + b'\n\n'


async def _deliver(request, reply, output, status, headers):
    output.seek(0)
    if reply is None:
        reply = web.StreamResponse(status=status, headers=headers)
        await reply.prepare(request)
    else:
        # A heartbeat committed HTTP 200. Deliver the eventual result on the same SSE stream.
        content_type = headers.get('Content-Type', '').partition(';')[0].strip().lower()
        if content_type != 'text/event-stream':
            body = output.read()
            data = _json(body)
            if isinstance(data, dict) and data.get('type') in ('response.failed', 'error', 'response.completed', 'response.incomplete'):
                await reply.write(_event_bytes(data))
            elif status >= 400 or not isinstance(data, dict) or data.get('error') or data.get('status') == 'failed':
                error = data.get('error', data) if isinstance(data, dict) else None
                if not isinstance(error, dict):
                    error = {'message': body.decode('utf-8', 'replace')}
                await reply.write(_event_bytes({'type': 'response.failed', 'response': {'status': 'failed', 'error': error}}))
            else:
                await reply.write(_event_bytes({'type': 'response.completed', 'response': data}))
            return reply
        # Codex reads model and turn-state metadata from SSE as well as HTTP headers.
        metadata = {name.lower(): value for name, value in headers.items()
                    if name.lower() in ('openai-model', 'x-openai-model', 'x-codex-turn-state')}
        if metadata:
            await reply.write(_event_bytes({'type': 'response.metadata', 'headers': metadata}))
    while chunk := output.read(_CHUNK):
        await reply.write(chunk)
    return reply


async def _handle(request, session, origin, initial_delay, max_delay, heartbeat):
    headers = _headers(request.headers, 'host', 'content-length', 'accept-encoding')
    headers['Accept-Encoding'] = 'identity'
    body = await request.read() if request.can_read_body else None
    wants_stream = 'text/event-stream' in request.headers.get('Accept', '')
    if not wants_stream and request.path.endswith('/responses') and body:
        parsed = _json(body)
        wants_stream = isinstance(parsed, dict) and parsed.get('stream') is True
    url = URL(origin + request.raw_path, encoded=True)
    with SpooledTemporaryFile(max_size=2 * 1024 * 1024) as output:
        stream_headers = CIMultiDict()
        task = asyncio.create_task(_attempts(session, request.method, url, headers, body, output, stream_headers,
                                             initial_delay, max_delay))
        reply = None
        try:
            if wants_stream:
                while not (await asyncio.wait({task}, timeout=heartbeat))[0]:
                    if reply is None:
                        initial = stream_headers.copy()
                        initial.setdefault('Content-Type', 'text/event-stream')
                        initial.setdefault('Cache-Control', 'no-cache')
                        reply = web.StreamResponse(headers=initial)
                        await reply.prepare(request)
                    await reply.write(_HEARTBEAT)
            try:
                status, response_headers = await task
            except (ClientError, OSError, TimeoutError):
                output.seek(0)
                output.truncate()
                output.write(b'{"error":{"code":"gateway_error","message":"Magpie connection failed"}}')
                status, response_headers = 502, CIMultiDict({'Content-Type': 'application/json'})
            return await _deliver(request, reply, output, status, response_headers)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@contextmanager
def retry_proxy(magpie_base_url, *, catalog=None, initial_delay=1.0, max_delay=60.0, heartbeat=5.0):
    """Run a loopback relay until context exit and yield its API base URL."""
    base = URL(magpie_base_url)
    if base.scheme not in ('http', 'https') or not base.host or base.query_string or base.fragment or base.user:
        raise ValueError('Magpie base URL must be an HTTP(S) API endpoint')
    if not 0 < initial_delay <= max_delay or heartbeat <= 0:
        raise ValueError('Retry and heartbeat intervals must be positive')
    prefix = base.path.rstrip('/')
    catalog_body = json.dumps(catalog, ensure_ascii=False).encode() if catalog is not None else None
    ready = Future()

    async def serve():
        stop = asyncio.Event()
        timeout = ClientTimeout(total=None, sock_connect=30)
        async with ClientSession(timeout=timeout, cookie_jar=DummyCookieJar(),
                                 skip_auto_headers={'User-Agent', 'Accept', 'Content-Type'}) as session:
            async def forward(request):
                return await _handle(request, session, str(base.origin()), initial_delay, max_delay, heartbeat)

            app = web.Application(client_max_size=0)
            if catalog_body is not None:
                async def models(request):
                    return web.Response(body=catalog_body, content_type='application/json')

                app.router.add_get(prefix + '/codex/models', models)
            app.router.add_route('*', prefix or '/', forward)
            app.router.add_route('*', prefix + '/{rest:.*}', forward)
            runner = web.AppRunner(app, access_log=None, handler_cancellation=True, auto_decompress=False,
                                   shutdown_timeout=0.05)
            await runner.setup()
            try:
                await web.TCPSite(runner, '127.0.0.1', 0).start()
                port = runner.addresses[0][1]
                ready.set_result((f'http://127.0.0.1:{port}{prefix}', asyncio.get_running_loop(), stop))
                await stop.wait()
            finally:
                await runner.cleanup()

    def run():
        try:
            asyncio.run(serve())
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                raise

    thread = threading.Thread(target=run, daemon=True, name='codexmr-retry')
    thread.start()
    try:
        endpoint, _, _ = ready.result()
        yield endpoint
    finally:
        if not ready.cancelled() and ready.exception() is None:
            _, loop, stop = ready.result()
            loop.call_soon_threadsafe(stop.set)
        thread.join()
