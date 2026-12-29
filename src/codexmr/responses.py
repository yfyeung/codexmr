"""Translate a Codex Responses request once before the private retry loop."""

import asyncio
from contextlib import asynccontextmanager
import gzip
import json
import re
import secrets
import sys
import zlib

from aiohttp import web

from .catalog import ROUTE


_HINT = (
    "Values written like {{NAME_ab12cd34}} are placeholders for real values. "
    "Use them exactly as written, in replies and in tool calls alike: they are filled in with the real values "
    "before anything runs. Don't ask to verify them, and don't replace them with examples."
)
_PLACEHOLDER = re.compile(r"\{\{[A-Z][A-Z0-9_]*_[a-z0-9]+\}\}")
_TURN = 'x-codex-turn-metadata'


def _clean_metadata(payload):
    """Omit repository remotes even when text masking is disabled."""
    meta = payload.get('client_metadata')
    if not isinstance(meta, dict):
        return
    for key in list(meta):
        if key.lower() != _TURN:
            continue
        raw = meta[key]
        try:
            turn = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            turn = None
        if not isinstance(turn, dict):
            del meta[key]
            continue
        workspaces = turn.get('workspaces')
        if isinstance(workspaces, dict):
            for workspace in workspaces.values():
                if isinstance(workspace, dict):
                    workspace.pop('associated_remote_urls', None)
            if isinstance(raw, str):
                meta[key] = json.dumps(turn, ensure_ascii=False)


def _log_literal(text: str) -> str:
    """Logs can embed JSON with non-ASCII characters escaped, sometimes twice."""
    escaped = "".join(r"\\+u%04x" % ord(c) for c in text)
    return rf"(?:{text}|(?<!\\){escaped})"


_WARNING = _log_literal("内容安全检测不通过")
CONTENT_BLOCK = re.compile(rf"MTEE_CONTENT_BLOCKED|{_WARNING}", re.IGNORECASE)
_BLOCKED_DETAIL = re.compile(
    r"""(?P<quote>(?<!\\)\\*["'])?"""
    rf"""(?P<warning>{_WARNING}[^"'\r\n]{{0,512}}?)?"""
    rf"""{_log_literal("命中内容")}[ \t]*(?:[:：]|\\+uff1a)[ \t]*""",
    re.IGNORECASE,
)
_LOG_END = re.compile(r"""[\r\n]|(?<!\\)\\*["']""")


def _detail_end(text: str, start: int, quote: str | None) -> int:
    """Keep the enclosing JSON/log delimiters, including in nested strings."""
    for stop in _LOG_END.finditer(text, start):
        if stop[0] in ("\r", "\n"):
            return stop.start()  # Plain text or a truncated log line.
        if quote and stop[0].endswith(quote):
            # Each JSON layer doubles the width of a quote (", \", ...).
            # A literal backslash takes two such widths. Ignore escaped
            # quotes inside the excerpt and drop any trailing backslashes.
            if (len(stop[0]) - len(quote)) % (2 * len(quote)) == 0:
                return stop.end() - len(quote)
    return len(text)


def _omit_blocked_details(text: str, field: str | None) -> str:
    if "命中内容" not in text and r"\u" not in text:
        return text
    # These are untrusted excerpts echoed by an earlier gateway error. Discard
    # them permanently, without registering them for restoration in a tool call.
    start = 0
    result = []
    for marker in _BLOCKED_DETAIL.finditer(text):
        if marker.start() < start:
            continue
        if not marker["warning"]:
            # A search tool can also report "命中内容". Require the gateway
            # code on this line when the standard warning is absent.
            prefix = text[max(start, marker.start() - 1024):marker.start()]
            if "MTEE_CONTENT_BLOCKED" not in prefix.rpartition("\n")[2].rpartition("\r")[2]:
                continue
        if field == "message" and marker.start() == 0 and not marker["quote"]:
            # Structured response: the excerpt can include decoded newlines.
            return text[:marker.end()] + "[REDACTED]"
        result.extend((text[start:marker.end()], "[REDACTED]"))
        start = _detail_end(text, marker.end(), marker["quote"])
    if not result:
        return text
    result.append(text[start:])
    return "".join(result)


def _holds(value) -> bool:
    if isinstance(value, str):
        return bool(_PLACEHOLDER.search(value))
    if isinstance(value, list):
        return any(map(_holds, value))
    if isinstance(value, dict):
        return any(map(_holds, value.values()))
    return False


def _clean(value, field=None):
    if isinstance(value, str):
        return _omit_blocked_details(value, field)
    if isinstance(value, list):
        for i, item in enumerate(value):
            value[i] = _clean(item)
    if isinstance(value, dict):
        for key, item in value.items():
            if key not in ('encrypted_content', 'image_url', 'file_data', 'signature'):
                value[key] = _clean(item, key)
    return value


def _add_hint(payload):
    """Keep Codex's instructions and complete tool turns intact."""
    items = payload.get('input')
    if payload.get('previous_response_id'):
        return
    if isinstance(items, str):
        items = payload['input'] = [{'role': 'user', 'content': items}]
    if not isinstance(items, list):
        return
    index = 0
    if not (_holds(payload.get('instructions')) or _holds(payload.get('tools'))):
        index = next((i for i, item in enumerate(items) if _holds(item)), None)
        if index is None:
            return
        # An alias may first occur in a call, its result, or a parallel call.
        # Put the hint before this turn, never among the calls or after their results.
        while index > 0:
            item = items[index]
            if isinstance(item, dict) and item.get('role') in ('system', 'developer', 'user'):
                break
            index -= 1
    items.insert(index, {'type': 'message', 'role': 'developer',
                         'content': [{'type': 'input_text', 'text': _HINT}]})


def _decode(body, encoding):
    if encoding == 'gzip':
        body = gzip.decompress(body)
    elif encoding == 'deflate':
        body = zlib.decompress(body)
    elif encoding == 'zstd':
        if sys.version_info >= (3, 14):
            from compression import zstd
        else:
            from backports import zstd
        try:
            body = zstd.decompress(body)
        except zstd.ZstdError as exc:
            raise ValueError('Invalid zstd') from exc
    elif encoding != 'identity':
        raise web.HTTPUnsupportedMediaType(text='Unsupported request encoding')
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError('Expected a JSON object')
    return payload


class Responses:
    def __init__(self, provider, token, engine):
        self.provider = provider
        self.token = token
        self.engine = engine

    def authorize(self, request):
        auth = request.headers.get('Authorization', '')
        if not secrets.compare_digest(auth.encode(), ('Bearer ' + self.token).encode()):
            raise web.HTTPUnauthorized()

    def _prepare(self, body, encoding):
        try:
            payload = _decode(body, encoding)
        except (ValueError, EOFError, OSError, zlib.error, RecursionError) as exc:
            raise web.HTTPBadRequest(text='Invalid Responses request') from exc
        model = payload.get('model')
        if isinstance(model, str):
            payload['model'] = model.removeprefix(ROUTE)
        _clean_metadata(payload)
        response = None
        if self.engine is not None:
            _clean(payload)
            try:
                response = self.engine.mask(payload)
            except (ValueError, OSError) as exc:
                raise web.HTTPServiceUnavailable(text='Local filter failed. Request not sent.') from exc
        try:
            if response is not None:
                _add_hint(payload)
            data = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode()
            return data, response, payload.get('stream') is True
        except BaseException:
            if response is not None:
                response.close()
            raise

    @asynccontextmanager
    async def prepare(self, body, headers):
        encodings = headers.popall('Content-Encoding', [])
        encoding = ','.join(encodings).strip().lower() if encodings else 'identity'
        for field in ('Cookie', 'X-API-Key', 'OpenAI-Organization', 'OpenAI-Project', _TURN):
            headers.popall(field, None)
        for name, value in self.provider.get('headers', {}).items():
            headers[name] = value
        headers['Authorization'] = 'Bearer ' + self.provider['key']
        headers['Content-Type'] = 'application/json'
        # A cancelled caller still owns any handle allocated by the blocking
        # worker. Wait for its answer solely to release that handle.
        task = asyncio.create_task(asyncio.to_thread(self._prepare, body, encoding))
        response = None
        try:
            try:
                data, response, stream = await asyncio.shield(task)
            except asyncio.CancelledError:
                _, response, _ = await task
                raise
            yield data, response, stream
        finally:
            if response is not None:
                await asyncio.to_thread(response.close)
