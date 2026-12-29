"""Retry model requests across transient gateway failures and exhausted credit."""

import asyncio
import json
import logging
import os
import secrets
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import SpooledTemporaryFile

from aiohttp import (ClientConnectionError, ClientError, ClientPayloadError, ClientSession,
                     ClientTimeout, DummyCookieJar, web)
from multidict import CIMultiDict
from yarl import URL

from .responses import CONTENT_BLOCK


_LOG = logging.getLogger(__name__)
_CREDIT = 'credit_balance_exhausted'
DEFAULT_ATTEMPT_TIMEOUT = 900
_PROGRESS_INTERVAL = 30
_RETRY_STATUSES = (408, 429, 500, 502, 503, 504)
_TRANSIENT_CODES = ('request_timeout', 'upstream_timeout', 'gateway_timeout', 'server_error',
                    'rate_limit_exceeded', 'rate_limit_error', 'service_unavailable')
# Codex waits for a complete EventSource event. A comment alone doesn't reset its timer.
_HEARTBEAT = b'data: {"type":"codexmr.keepalive"}\n\n'
_TURN_HEADERS = ('openai-model', 'x-openai-model', 'x-codex-turn-state')
_CHUNK = 64 * 1024
_HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
                'proxy-connection', 'te', 'trailer', 'transfer-encoding', 'upgrade'}


def _seconds(name, value):
    try:
        seconds = float(value)
    except (ValueError, TypeError, OverflowError):
        seconds = 0
    if not 0 < seconds <= threading.TIMEOUT_MAX:
        raise ValueError(f'{name} must be a positive number of seconds')
    return seconds


def retry_log_path(env):
    path = env.get('CODEXMR_RETRY_LOG')
    if path == '0':
        return None
    if path:
        return Path(path).expanduser().absolute()
    home = Path(env.get('HOME') or Path.home())
    return Path(env.get('XDG_STATE_HOME') or home / '.local/state') / 'codexmr/retry.jsonl'


@dataclass(frozen=True)
class _Policy:
    initial_delay: float
    max_delay: float
    heartbeat: float
    attempt_timeout: float
    retry_log: Path | None


class _Progress:
    """Track a single downstream request across attempts, even while reads block."""

    def __init__(self, path):
        self.path = path
        self.request = secrets.token_hex(8)
        self.started = time.monotonic()
        self.attempt = 0
        self.timer = None

    def start(self, timeout):
        self.attempt += 1
        self.attempt_started = time.monotonic()
        self.phase = 'headers'
        self.status = None
        self.failed = False
        self.emit('attempt', timeout_s=timeout)

    def emit(self, event, **fields):
        if self.path is None:
            return
        now = time.monotonic()
        # Use only local identifiers, timings, fixed reason codes and HTTP status.
        record = dict(ts=time.time(), pid=os.getpid(), request=self.request, event=event,
                      attempt=self.attempt, phase=self.phase, status=self.status,
                      elapsed_s=round(now - self.started, 3),
                      attempt_s=round(now - self.attempt_started, 3), **fields)
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW
            fd = os.open(self.path, flags, 0o600)
            try:
                os.write(fd, (json.dumps(record, separators=(',', ':')) + '\n').encode())
            finally:
                os.close(fd)
        except (OSError, ValueError):
            pass  # Diagnostics must not interrupt an active session.

    def schedule(self):
        if self.path is not None:
            self.timer = asyncio.get_running_loop().call_later(_PROGRESS_INTERVAL, self._waiting)

    def _waiting(self):
        self.emit('waiting')
        self.schedule()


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
    # A content rejection can quote an entire upstream credit error. Only
    # the outer rejection describes this attempt.
    router = error.get('routify_response')
    if (isinstance(router, dict) and router.get('error_message') == 'MTEE_CONTENT_BLOCKED'
            or error.get('code') == 'MTEE_CONTENT_BLOCKED'):
        return False
    if error.get('code') == _CREDIT or error.get('type') == _CREDIT:
        return True
    # Older gateway errors can contain a nested JSON envelope.
    message = error.get('message')
    if wrapped and isinstance(message, str) and _CREDIT in message:
        _, marker, inner = message.rpartition('upstream: ')
        nested = _json(inner if marker else message)
        if isinstance(nested, dict):
            return _credit_error(nested.get('error', nested), wrapped=False)
    return False


def _retry_reason(data, *, status, event=''):
    if not isinstance(data, dict):
        return None
    kind = data.get('type') or event
    failed = status >= 400 or kind in ('error', 'response.failed') or data.get('status') == 'failed'
    error_envelope = not kind and not data.get('status') and 'error' in data
    if not (failed or error_envelope):
        return None
    if CONTENT_BLOCK.search(str(data)):
        return None
    response = data.get('response')
    errors = [data.get('error'), data]
    if kind == 'response.failed' and isinstance(response, dict):
        errors.append(response.get('error'))
    if any(_credit_error(error) for error in errors):
        return _CREDIT
    # A failed Responses event can arrive over HTTP 200 after tool deltas.
    if status < 400:
        for error in errors:
            if isinstance(error, dict):
                for field in ('code', 'type'):
                    if error.get(field) in _TRANSIENT_CODES:
                        return error[field]
    return None


def _retry_after(raw):
    if raw:
        try:
            if raw.strip().isdigit():
                seconds = float(raw)
                return seconds if seconds <= threading.TIMEOUT_MAX else 0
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


async def _collect(upstream, output, progress):
    """Keep the attempt private until its terminal event, even after tool-call deltas."""
    if upstream.status in _RETRY_STATUSES:
        # Some gateways wrap a terminal content rejection in a transient status.
        body = await upstream.read()
        data = _json(body)
        if not CONTENT_BLOCK.search(str(data) if data is not None else body.decode(errors='replace')):
            return _retry_reason(data, status=upstream.status) or 'http_status'
        output.write(body)
        return None
    if upstream.content_type == 'text/event-stream':
        async for frame in _frames(upstream.content):
            event, data = _event(frame)
            if reason := _retry_reason(data, status=upstream.status, event=event):
                return reason
            output.write(frame)
            if event in ('response.completed', 'response.incomplete', 'response.failed', 'error', '[DONE]'):
                progress.failed = event in ('response.failed', 'error')
                return None
            if isinstance(data, dict) and data.get('error'):
                progress.failed = True
                return None
        if upstream.status == 200:
            # Includes empty streams and keepalives without a terminal event.
            raise ClientPayloadError('Missing terminal Responses event')
        return None
    if upstream.status >= 400 or upstream.content_type.endswith('json'):
        body = await upstream.read()
        data = _json(body)
        if reason := _retry_reason(data, status=upstream.status):
            return reason
        progress.failed = isinstance(data, dict) and (
            bool(data.get('error')) or data.get('status') == 'failed' or data.get('type') in ('error', 'response.failed'))
        output.write(body)
    else:
        async for chunk in upstream.content.iter_chunked(_CHUNK):
            output.write(chunk)
    return None


async def _attempts(session, method, url, headers, body, output, stream_headers, policy):
    model_request = method == 'POST' and url.path.rstrip('/').endswith(
        ('/responses', '/responses/compact', '/responses/input_tokens'))
    progress = _Progress(policy.retry_log if model_request else None)
    progress.schedule()
    delay = policy.initial_delay
    try:
        while True:
            output.seek(0)
            output.truncate()
            stream_headers.clear()
            progress.start(policy.attempt_timeout)
            wait = delay
            # One deadline covers pool acquisition, connect, headers and the entire
            # response. Only this task is timed out, never the downstream heartbeats.
            deadline = asyncio.timeout(policy.attempt_timeout if model_request else None)
            try:
                async with deadline, session.request(method, url, headers=headers, data=body,
                                                     allow_redirects=False) as upstream:
                    status = progress.status = upstream.status
                    response_headers = _headers(upstream.headers, 'content-length', 'content-encoding')
                    if method == 'HEAD' or status == 304:
                        response_headers = _headers(upstream.headers)
                    if not model_request:
                        async for chunk in upstream.content.iter_chunked(_CHUNK):
                            output.write(chunk)
                        return status, response_headers
                    progress.phase = 'sse' if upstream.content_type == 'text/event-stream' else 'body'
                    if status == 200 and progress.phase == 'sse':
                        # A heartbeat can commit these headers before this attempt
                        # times out. Deliver turn state only from the final response.
                        stream_headers.update(_headers(response_headers, *_TURN_HEADERS))
                    wait = max(delay, _retry_after(upstream.headers.get('Retry-After')))
                    reason = await _collect(upstream, output, progress)
                if reason is None:
                    progress.emit('terminal_error' if status >= 400 or progress.failed else 'complete')
                    return status, response_headers
            except (ClientConnectionError, ClientPayloadError, TimeoutError) as exc:
                if not model_request:
                    raise
                if deadline.expired():
                    reason = 'attempt_timeout'
                else:
                    reason = 'socket_timeout' if isinstance(exc, TimeoutError) else 'connection_lost'
            stream_headers.clear()
            progress.emit('retry', reason=reason, wait_s=wait)
            if progress.attempt == 1 or progress.attempt % 30 == 0:
                _LOG.warning('codexmr 第 %d 次尝试失败 (%s, %s, %s)，%g 秒后重试',
                             progress.attempt, reason, progress.phase,
                             f'HTTP {progress.status}' if progress.status else '未收到响应头', wait)
            progress.phase = 'backoff'
            await asyncio.sleep(wait)
            delay = min(delay * 2, policy.max_delay)
    except asyncio.CancelledError:
        progress.emit('cancelled')
        raise
    finally:
        if progress.timer is not None:
            progress.timer.cancel()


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
        metadata = {name.lower(): value for name, value in headers.items() if name.lower() in _TURN_HEADERS}
        if metadata:
            await reply.write(_event_bytes({'type': 'response.metadata', 'headers': metadata}))
    while chunk := output.read(_CHUNK):
        await reply.write(chunk)
    return reply


def _restore(response, raw, output, content_type):
    raw.seek(0)
    if content_type.partition(';')[0].strip().lower() == 'text/event-stream':
        for chunk in response.stream(raw):
            output.write(chunk)
    else:
        output.write(response.response(raw.read()))


async def _handle(request, session, url, policy, relay):
    if relay is not None:
        relay.authorize(request)
    headers = _headers(request.headers, 'host', 'content-length', 'accept-encoding')
    headers['Accept-Encoding'] = 'identity'
    body = await request.read() if request.can_read_body else b''
    if relay is not None:
        prepared = relay.prepare(body, headers)
    else:
        parsed = _json(body) if request.path.endswith('/responses') else None
        prepared = nullcontext((body, None, isinstance(parsed, dict) and parsed.get('stream') is True))
    async with prepared as (data, response, stream):
        stream = stream or 'text/event-stream' in request.headers.get('Accept', '')
        return await _exchange(request, session, url, headers, data, stream, response, policy)


async def _exchange(request, session, url, headers, body, wants_stream, response, policy):
    with SpooledTemporaryFile(max_size=2 * 1024 * 1024) as output:
        stream_headers = CIMultiDict()
        task = asyncio.create_task(_attempts(session, request.method, url, headers, body, output,
                                             stream_headers, policy))
        reply = None
        try:
            if wants_stream:
                while not (await asyncio.wait({task}, timeout=policy.heartbeat))[0]:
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
                output.write(b'{"error":{"code":"gateway_error","message":"Upstream connection failed"}}')
                status, response_headers = 502, CIMultiDict({'Content-Type': 'application/json'})
            if response is not None and status < 400:
                # Restore only the final attempt. Do not expose a partial tool
                # call if the worker rejects a placeholder from another request.
                with SpooledTemporaryFile(max_size=2 * 1024 * 1024) as restored:
                    restoring = asyncio.create_task(asyncio.to_thread(
                        _restore, response, output, restored, response_headers.get('Content-Type', '')))
                    try:
                        await asyncio.shield(restoring)
                    except asyncio.CancelledError:
                        # The thread still owns both files and the worker handle.
                        await asyncio.gather(restoring, return_exceptions=True)
                        raise
                    except (OSError, ValueError):
                        restored.seek(0)
                        restored.truncate()
                        restored.write(b'{"error":{"code":"filter_error","message":"Local restoration failed"}}')
                        status, response_headers = 502, CIMultiDict({'Content-Type': 'application/json'})
                    return await _deliver(request, reply, restored, status, response_headers)
            return await _deliver(request, reply, output, status, response_headers)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@contextmanager
def retry_proxy(upstream_base_url, *, catalog=None, initial_delay=None, max_delay=None, heartbeat=5.0,
                attempt_timeout=None, retry_log=None, relay=None):
    """Run a loopback relay until context exit and yield its API base URL."""
    base = URL(upstream_base_url)
    if base.scheme not in ('http', 'https') or not base.host or base.query_string or base.fragment or base.user:
        raise ValueError('Upstream base URL must be an HTTP(S) API endpoint')
    if attempt_timeout is None:
        attempt_timeout = os.environ.get('CODEXMR_ATTEMPT_TIMEOUT', DEFAULT_ATTEMPT_TIMEOUT)
    if initial_delay is None:
        initial_delay = os.environ.get('CODEXMR_RETRY_INTERVAL', 1.0)
    delay = _seconds('CODEXMR_RETRY_INTERVAL', initial_delay)
    maximum = delay if max_delay is None else _seconds('max_delay', max_delay)
    if maximum < delay:
        raise ValueError('max_delay must be at least initial_delay')
    policy = _Policy(delay, maximum, _seconds('heartbeat', heartbeat),
                     _seconds('CODEXMR_ATTEMPT_TIMEOUT', attempt_timeout),
                     Path(retry_log) if retry_log is not None else None)
    prefix = '/v1' if relay is not None else base.path.rstrip('/')
    catalog_body = json.dumps(catalog, ensure_ascii=False).encode() if catalog is not None else None
    ready = Future()

    async def serve():
        stop = asyncio.Event()
        timeout = ClientTimeout(total=None, sock_connect=30)
        async with ClientSession(timeout=timeout, cookie_jar=DummyCookieJar(),
                                 skip_auto_headers={'User-Agent', 'Accept', 'Content-Type'}) as session:
            async def forward(request):
                suffix = request.raw_path[len(prefix):]
                url = URL(str(base).rstrip('/') + suffix, encoded=True)
                return await _handle(request, session, url, policy, relay)

            app = web.Application(client_max_size=0)
            if catalog_body is not None:
                async def models(request):
                    if relay is not None:
                        relay.authorize(request)
                    return web.Response(body=catalog_body, content_type='application/json')

                app.router.add_get(prefix + '/codex/models', models)
            if relay is not None:
                for route in ('/responses', '/responses/compact', '/responses/input_tokens'):
                    app.router.add_post(prefix + route, forward)
            else:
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
