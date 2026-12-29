"""Forward agy requests to ModelRouter, select per-model API keys, and retry known failures."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import re
import secrets
import selectors
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from contextlib import suppress
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from . import magpie, masking
else:  # launch_with_retry starts this file by absolute path.
    import magpie
    import masking


AGY_CARBON_MODEL = "gemini-4-carbon"
CARBON_MODEL = f"vertex_ai.{AGY_CARBON_MODEL}"
AGY_CARBON_TIERS = tuple(f"{AGY_CARBON_MODEL}-{effort}" for effort in ("high", "medium", "low"))
AGY_CARBON_IDS = (AGY_CARBON_MODEL, *AGY_CARBON_TIERS)
VERTEX_CARBON_TIERS = tuple(f"vertex_ai.{model}" for model in AGY_CARBON_TIERS)
VERTEX_CARBON_NAMES = {
    model: f"Vertex AI Gemini 4 Carbon ({model.rsplit('-', 1)[1].title()})"
    for model in VERTEX_CARBON_TIERS
}

AGY_NEON_MODEL = "gemini-4-neon"
AGY_NEON_TIERS = tuple(f"{AGY_NEON_MODEL}-{effort}" for effort in ("high", "xhigh", "medium", "low"))
AGY_NEON_IDS = (AGY_NEON_MODEL, *AGY_NEON_TIERS)

CARBON_API_KEY_ENV = "MODELROUTER_API_KEY_OMNI"
NEON_API_KEY_ENV = "MODELROUTER_API_KEY_CUA"
PROXY_CARBON_KEY_ENV = "AGYMR_PROXY_CARBON_KEY"
PROXY_NEON_KEY_ENV = "AGYMR_PROXY_NEON_KEY"


def needs_model_catalog(models: str) -> bool:
    return any(model in VERTEX_CARBON_NAMES for model in models.split(","))


def _model_catalog(models: str) -> bytes:
    """agy reads the Gemini list format on both discovery endpoints.

    Its static CSV has no display labels for custom providers. Keep the IDs
    for routing and allow agy to supply its own labels for built-in models.
    """
    entries = []
    for model in models.split(","):
        entry = {"name": f"models/{model}"}
        if model in VERTEX_CARBON_NAMES:
            entry["displayName"] = VERTEX_CARBON_NAMES[model]
        entries.append(entry)
    return json.dumps({"models": entries}).encode()


_VERTEX_CARBON_PATH = re.compile(
    rf"^(/v1(?:beta)?/models/)((?:vertex_ai\.)?{AGY_CARBON_MODEL})-(?:high|medium|low)"
    r"(?=:(?:generateContent|streamGenerateContent|countTokens)(?:\?|$))"
)
_VERTEX_MODEL_FROM_PATH = re.compile(
    r"^/v1(?:beta)?/models/([^/:?]+)(?::(?:generateContent|streamGenerateContent|countTokens))?(?:\?|$)"
)

_ACCOUNT = re.compile(
    r"account (?:type|tier|plan|pool|quota|balance|unavailable|disabled|suspended|exhausted)"
    r"|account (?:is |has been )?(?:not (?:eligible|supported)|ineligible|disabled|suspended|deactivated)"
    r"|(?:ineligible|eligible paid billing|billing|no (?:available|healthy|eligible|usable)) accounts?\b"
    r"|no accounts? (?:is |are )?(?:available|eligible)"
    r"|not (?:available|supported|enabled) for (?:your|this) account"
    r"|quota (?:has been |is )?(?:exceeded|exhausted|depleted)|insufficient (?:quota|credits|balance)"
    r"|rate limit(?:ed| exceeded| reached)|resource exhausted"
    r"|(?:账号|帐号|账户)(?:类型|等级|池|不可用|不支持|不符合|受限|余额不足|配额)"
    r"|(?:无可用|没有可用|不支持的)(?:账号|帐号|账户)|(?:配额|额度)(?:不足|耗尽|已用完)",
    re.IGNORECASE,
)
_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}
_PROBE_LIMIT = 128 * 1024
DEFAULT_ATTEMPT_TIMEOUT = 900
_PASSTHROUGH_SOCKET_TIMEOUT = 300
_RETRY_INTERVAL = 1.0
_RETRY_STATUSES = (408, 429, 500, 502, 503, 504)
_PROGRESS_INTERVAL = 30
_HEARTBEAT_INTERVAL = 5
_TIMEOUT = re.compile(
    r"\b(?:request timed out|timed out waiting for a response from the server|"
    r"stream idle timeout|deadline exceeded|gateway time[ ]?out)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_TOKEN_LIMIT = re.compile(
    r"(?:unknown name|unrecognized (?:request )?(?:argument|parameter)|unsupported parameter)"
    r"[^\w]{1,12}max_completion_tokens\b", re.IGNORECASE,
)
_UNSUPPORTED_MODEL_TURN = re.compile(
    r"\brequests?\s+ending\s+with\s+(?:a\s+model|an\s+assistant)\s+turn\s+"
    r"(?:are|is)\s+(?:not\s+supported|unsupported)\b",
    re.IGNORECASE,
)


def is_carbon_model(model: Optional[str]) -> bool:
    if not model:
        return False
    stripped = model.strip().removeprefix("vertex_ai.")
    return stripped in AGY_CARBON_IDS


def normalize_carbon_model(model: str) -> str:
    """Resolve a Carbon effort suffix without changing the selected provider."""
    if model in AGY_CARBON_TIERS:
        return AGY_CARBON_MODEL
    if model.removeprefix("vertex_ai.") in AGY_CARBON_TIERS:
        return CARBON_MODEL
    return model


def _apply_vertex_carbon_effort(path: str, payload: dict, model: Optional[str]) -> bool:
    """Custom model variants carry the selected effort in their ID in agy."""
    if model not in VERTEX_CARBON_TIERS:
        return False
    effort = model.rsplit("-", 1)[1]
    if path.partition("?")[0] == "/v1/chat/completions":
        payload["reasoning_effort"] = effort
        return True
    if not re.search(r":(?:generateContent|streamGenerateContent)(?:\?|$)", path):
        return False
    # Gemini accepts either spelling. A thinking level replaces agy's generic
    # custom-model token budget, while includeThoughts and other settings stay.
    config_key = "generation_config" if "generation_config" in payload else "generationConfig"
    config = payload.setdefault(config_key, {})
    thinking_key = "thinking_config" if "thinking_config" in config else "thinkingConfig"
    thinking = config.setdefault(thinking_key, {})
    snake = thinking_key == "thinking_config"
    for key in ("thinkingBudget", "thinking_budget", "thinkingLevel", "thinking_level"):
        thinking.pop(key, None)
    thinking["thinking_level" if snake else "thinkingLevel"] = effort.upper()
    return True


def is_neon_model(model: Optional[str]) -> bool:
    if not model:
        return False
    stripped = model.strip().removeprefix("vertex_ai.")
    return stripped in AGY_NEON_IDS


def _extract_request_model(path: str, payload: object) -> Optional[str]:
    match = _VERTEX_MODEL_FROM_PATH.match(path)
    if match:
        return unquote(match.group(1))
    if isinstance(payload, dict):
        raw = payload.get("model")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _apply_api_key(headers: Dict[str, str], api_key: str) -> None:
    has_auth = False
    for key in list(headers.keys()):
        lower = key.lower()
        if lower == "authorization":
            headers[key] = f"Bearer {api_key}"
            has_auth = True
        elif lower == "x-goog-api-key":
            headers[key] = api_key
            has_auth = True
    if not has_auth:
        headers["Authorization"] = f"Bearer {api_key}"


def _retryable_error(value) -> bool:
    """Only inspect error fields. A successful reply may quote the same text."""
    if isinstance(value, dict):
        fields = ("error", "message", "detail", "code", "type", "status", "error_message",
                  "suitable_provider_error")
        return any(_retryable_error(value.get(k)) for k in fields)
    if value in _RETRY_STATUSES or value in ("408", "429", "500", "502", "503", "504"):
        return True
    if not isinstance(value, str):
        return False
    text = value.replace("_", " ").replace("-", " ")
    return bool(_ACCOUNT.search(text) or _UNSUPPORTED_MODEL_TURN.search(text)
                or _TIMEOUT.search(text)
                or text.strip().lower() in ("timeout", "request timeout", "upstream timeout"))


def _decode_event(data):
    try:
        return json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        return data.decode(errors="replace")


def _retryable_data(data: bytes, *, http_error: bool = False) -> bool:
    obj = _decode_event(data)
    return _retryable_event(obj, http_error=http_error) and not masking.CONTENT_BLOCK.search(str(obj))


def _retryable_event(obj, *, http_error: bool = False) -> bool:
    if not isinstance(obj, dict):
        return http_error and _retryable_error(obj)
    router = obj.get("routify_response")
    router_failed = isinstance(router, dict) and router.get("success") is False
    if router_failed:
        provider = obj.get("suitable_provider_error") or router.get("suitable_provider_error")
        # ModelRouter can hide the provider's error behind this failover envelope.
        reason = router.get("error_message")
        if reason == "failover: non_2xx_status" and not (provider or obj.get("error")):
            return True
        if (reason == "UPSTREAM_PARAMETER_ILLEGAL"
                and _UNSUPPORTED_TOKEN_LIMIT.search(json.dumps(provider))):
            return True
        if _retryable_error(router):
            return True
    if http_error or router_failed or obj.get("type") == "error":
        return _retryable_error(obj)
    return _retryable_error(obj.get("error"))


def _retryable_body(body: bytes, *, http_error: bool) -> bool:
    # An HTTP block can echo a retryable error, even in a separate SSE frame.
    if http_error and masking.CONTENT_BLOCK.search(body.decode(errors="replace")):
        return False
    body = body.lstrip()
    if body.startswith((b"data:", b"event:", b":", b"id:")):
        # Some HTTP errors put the JSON on the line after an empty data: prefix.
        if http_error:
            body = re.sub(rb"(?m)^data:[ \t]*\r?\n[ \t]*(?=\{)", b"data: ", body)
        return any(_retryable_data(line[5:].strip(), http_error=http_error)
                   for line in body.splitlines() if line.startswith(b"data:"))
    return _retryable_data(body, http_error=http_error)


def _retry_seconds(header: Optional[str], fallback: float) -> float:
    if header:
        try:
            if header.strip().isdigit():
                seconds = int(header)
                return max(fallback, seconds) if seconds <= threading.TIMEOUT_MAX else fallback
            return max(fallback, parsedate_to_datetime(header).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            pass
    return fallback


def _positive_seconds(env: dict, name: str, default: float) -> float:
    try:
        seconds = float(env.get(name, default))
    except (TypeError, ValueError, OverflowError):
        seconds = -1
    if not 0 < seconds <= threading.TIMEOUT_MAX:
        raise ValueError(f"{name} must be a positive number of seconds")
    return seconds


def attempt_timeout(env: dict) -> float:
    return _positive_seconds(env, "AGYMR_ATTEMPT_TIMEOUT", DEFAULT_ATTEMPT_TIMEOUT)


def retry_interval(env: dict) -> float:
    return _positive_seconds(env, "AGYMR_RETRY_INTERVAL", _RETRY_INTERVAL)


def retry_log_path(env: dict) -> Optional[Path]:
    path = env.get("AGYMR_RETRY_LOG")
    if path == "0":
        return None
    if path:
        return Path(path).expanduser().absolute()
    home = Path(env.get("HOME") or Path.home())
    state = Path(env.get("XDG_STATE_HOME") or home / ".local/state")
    return state / "agymr/retry.jsonl"


def _log_event(path: Path, **fields):
    # Multiple proxies can share the log. Append each record in a single write
    # and never pass URLs, headers, payloads or exception messages here.
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            record = dict(time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), pid=os.getpid(), **fields)
            os.write(fd, (json.dumps(record, separators=(",", ":")) + "\n").encode())
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass  # An unavailable diagnostic file cannot break the stream.


def _end_to_end_headers(headers):
    items = list(headers.items())
    omit = _HOP_HEADERS.union(
        token.strip().lower()
        for name, value in items if name.lower() == "connection"
        for token in value.split(",")
    )
    return [(name, value) for name, value in items if name.lower() not in omit]


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class _UpstreamHandler(HTTPSHandler, HTTPHandler):
    def do_open(self, http_class, req, **kwargs):
        # A socket timeout bounds one recv, not the whole response. Keep the
        # socket on this request (the opener is shared) so the handler can
        # interrupt even a trickle of incomplete headers or SSE lines.
        class Connection(http_class):
            def connect(self):
                super().connect()
                req.upstream = self.sock
                if hasattr(req, "cancelled") and req.cancelled.is_set():
                    self.close()
                    raise TimeoutError

        return super().do_open(Connection, req, **kwargs)


def _open(opener, request, timeout):
    try:
        return opener.open(request, timeout=timeout)
    except HTTPError as exc:
        return exc


def _retry_cause(exc):
    cause = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(cause, (TimeoutError, socket.timeout)):
        return "socket_timeout"
    if isinstance(cause, (ConnectionError, http.client.IncompleteRead, ssl.SSLEOFError, socket.gaierror)):
        return "connection_error"
    return None


def _error_category(data):
    # Only classify a response already known to be retryable. Never log the text.
    text = data.decode(errors="replace").replace("_", " ").replace("-", " ")
    if _UNSUPPORTED_MODEL_TURN.search(text):
        return "model_turn"
    if _TIMEOUT.search(text):
        return "gateway_timeout"
    if _ACCOUNT.search(text):
        return "account_or_quota"
    return "gateway_error"


def _turn_summary(payload):
    """Summarize only the latest tool round. Never copy arbitrary strings to the log."""
    if not isinstance(payload, dict):
        return {}
    messages = payload.get("contents") or payload.get("messages")
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        return {}
    role = messages[-1].get("role")
    if role not in ("model", "assistant", "user", "tool", "function", "system", "developer"):
        role = "unknown"
    calls = results = 0
    for message in reversed(messages):
        if not isinstance(message, dict):
            break
        sender = message.get("role")
        parts = message.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict):
                    calls += int("functionCall" in part or "function_call" in part)
                    results += int("functionResponse" in part or "function_response" in part)
        if sender in ("assistant", "model"):
            tools = message.get("tool_calls")
            calls += len(tools) if isinstance(tools, list) else int("function_call" in message)
            break
        if sender in ("tool", "function"):
            results += 1
        elif sender != "user" or not results:
            break
    summary = dict(last_role=role, tool_calls=calls, tool_results=results)
    last_parts = messages[-1].get("parts")
    if isinstance(last_parts, list):
        keys = {key for part in last_parts if isinstance(part, dict) for key in part}
        summary["mixed_tool_text"] = "text" in keys and bool(keys & {"functionResponse", "function_response"})
    return summary


class _StreamProgress:
    """Track generation events separately from transport keepalives."""

    def __init__(self):
        self.events = 0
        self.updated = None
        self.output = False
        self.tool = False
        self.finished = False
        self.vertex_text = False
        self.openai = False
        self.terminal = False

    def observe(self, event, error_event):
        obj = _decode_event(event)
        router = obj.get("routify_response") if isinstance(obj, dict) else None
        failed = (error_event or (isinstance(router, dict) and router.get("success") is False)
                  or (isinstance(obj, dict) and (obj.get("error") or obj.get("type") == "error")))
        if failed or not isinstance(obj, dict):
            if masking.CONTENT_BLOCK.search(str(obj)):
                self.terminal = True
            elif _retryable_event(obj, http_error=error_event):
                return _error_category(event)
            elif failed:
                self.terminal = True
            else:
                return "malformed_stream"
            return None
        self.events += 1
        self.updated = time.monotonic()
        feedback = obj.get("promptFeedback") or obj.get("prompt_feedback")
        if isinstance(feedback, dict) and (feedback.get("blockReason") or feedback.get("block_reason")):
            self.terminal = True
        for candidate in obj.get("candidates") or []:
            reason = candidate.get("finishReason") or candidate.get("finish_reason")
            if reason and reason != "FINISH_REASON_UNSPECIFIED":
                self.finished = True
                if reason not in ("STOP", "MAX_TOKENS"):
                    self.terminal = True
            for part in (candidate.get("content") or {}).get("parts") or []:
                if part.get("thought"):
                    continue
                if "functionCall" in part or "function_call" in part:
                    self.tool = True
                if part.get("text"):
                    self.vertex_text = True
                if any(k in part for k in ("inlineData", "inline_data", "fileData", "file_data")):
                    self.output = True
        for choice in obj.get("choices") or []:
            self.openai = True
            delta = choice.get("delta") or choice.get("message") or {}
            if delta.get("tool_calls") or delta.get("function_call"):
                self.tool = True
            if delta.get("content") or delta.get("refusal") or delta.get("audio") or choice.get("text"):
                self.output = True
            if choice.get("finish_reason"):
                self.finished = True
                if choice["finish_reason"] == "content_filter":
                    self.terminal = True

    def failure(self, *, done=False, framed=False):
        if not (self.output or self.vertex_text or self.tool):
            return "empty_stream"
        # Some Vertex gateways close after a plain text candidate without a
        # finishReason. Never use that fallback for a potential tool call.
        if not (done or self.finished or (framed and self.vertex_text and not self.tool and not self.openai)):
            return "incomplete_stream"
        return None


class _Attempt:
    """An isolated upstream reader. Only the handler can commit a reply to agy."""

    def __init__(self, request):
        # urllib mutates requests (including proxy settings). A late open must
        # never see the next attempt's socket, cancellation flag or headers.
        self.request = Request(request.full_url, request.data, dict(request.header_items()),
                               method=request.get_method())
        self.request.cancelled = threading.Event()
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.body = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
        self.progress = _StreamProgress()
        self.phase = "headers"
        self.completed_at = None
        self.status = None
        self.error = None
        self.retry = None
        self.response = None

    def read(self, opener, timeout, masked):
        try:
            with _open(opener, self.request, timeout) as response:
                if self.request.cancelled.is_set():
                    return
                self.response = response
                self.status = response.getcode()
                if masked and response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise OSError("Unsupported upstream encoding for masking")
                self.phase = "body"
                self.retry = self._collect(response)
        except Exception as exc:
            self.error = exc
        finally:
            with self.lock:
                self.completed_at = time.monotonic()
                self.done.set()
                if self.request.cancelled.is_set():
                    self.body.close()

    def close(self):
        with self.lock:
            if self.done.is_set():
                self.body.close()
                return
            self.request.cancelled.set()
            upstream = getattr(self.request, "upstream", None)
        if upstream is not None:
            with suppress(OSError):
                upstream.shutdown(socket.SHUT_RDWR)

    def _collect(self, response):
        content_type = response.headers.get_content_type()
        if self.status < 400 and content_type == "text/event-stream":
            self.phase = "sse"
            return self._collect_stream(response)
        if self.status >= 400 or content_type == "application/json":
            prefix = response.read(_PROBE_LIMIT)
            if self.status in _RETRY_STATUSES and not masking.CONTENT_BLOCK.search(prefix.decode(errors="replace")):
                return f"http_{self.status}"
            if _retryable_body(prefix, http_error=self.status >= 400):
                return _error_category(prefix)
            self.body.write(prefix)
        while not self.request.cancelled.is_set():
            chunk = response.read1(64 * 1024)
            if not chunk:
                break
            self.body.write(chunk)
        if response.length:
            return "incomplete_body"
        return None

    def _collect_stream(self, response):
        # Discard all text and tool calls if a retryable error follows them.
        data = []
        error_event = False
        state = self.progress
        while not self.request.cancelled.is_set():
            line = response.readline()
            self.body.write(line)
            if line.startswith(b"data:"):
                data.append(line[5:].strip())
            elif line.startswith(b"event:"):
                error_event = line[6:].strip() == b"error"
            elif not line.strip():
                if data == [b"[DONE]"]:
                    return state.failure(done=True)  # May precede a long wait for EOF.
                event = b"\n".join(data)
                if event:
                    try:
                        failure = state.observe(event, error_event)
                    except (AttributeError, TypeError, RecursionError):
                        return "malformed_stream"
                    if failure:
                        return failure
                    if state.terminal:
                        # Keep only the error or block, never a preceding partial tool call.
                        self.body.seek(0)
                        self.body.truncate()
                        if error_event:
                            self.body.write(b"event: error\n")
                        self.body.write(b"".join(b"data: " + part + b"\n" for part in data) + b"\n")
                        return None
                data.clear()
                error_event = False
            if not line:
                if response.length:
                    return "incomplete_stream"
                return state.failure(framed=response.length == 0 or response.chunked)


class RetryGateway(ThreadingHTTPServer):
    def __init__(self, env: dict, *, map_carbon: bool = False):
        self.base_url = env["AGY_LLM_GATEWAY_URL"]
        self.map_carbon = map_carbon
        models = env.get("AGY_LLM_GATEWAY_MODELS", "")
        self.catalog = _model_catalog(models) if needs_model_catalog(models) else None
        self.neon_xhigh = f"{AGY_NEON_MODEL}-xhigh" in models.split(",")
        self.carbon_key = env.get(PROXY_CARBON_KEY_ENV) or None
        self.neon_key = env.get(PROXY_NEON_KEY_ENV) or None
        self.retry_enabled = env.get("AGYMR_ACCOUNT_RETRY", "1") != "0"
        self.attempt_timeout = attempt_timeout(env) if self.retry_enabled else _PASSTHROUGH_SOCKET_TIMEOUT
        self.retry_interval = retry_interval(env) if self.retry_enabled else _RETRY_INTERVAL
        self.retry_log = retry_log_path(env) if self.retry_enabled else None
        self.mask_key = secrets.token_bytes(32) if masking.enabled(env) else None
        self.omitted_images = masking.image_exclusions(env)
        self.token = secrets.token_urlsafe(24)
        self.stopped = threading.Event()
        handlers = [_NoRedirect()]
        # Go's proxy selection always bypasses loopback, even without NO_PROXY.
        if _is_loopback(urlsplit(self.base_url).hostname or ""):
            handlers.append(ProxyHandler({}))
        ca = env.get("AGY_LLM_GATEWAY_CA_CERT")
        cert = env.get("AGY_LLM_GATEWAY_CLIENT_CERT")
        context = None
        if ca or cert:
            context = ssl.create_default_context(cafile=ca or None)
            if cert:
                context.load_cert_chain(cert, env.get("AGY_LLM_GATEWAY_CLIENT_KEY"))
        handlers.append(_UpstreamHandler(context=context))
        self.opener = build_opener(*handlers)
        self.engine = None
        super().__init__(("127.0.0.1", 0), _Handler)
        if self.mask_key and magpie.SUPPORTED:
            try:
                self.engine = magpie.Engine(env)
                if not self.engine.cached and env.get("AGYMR_GUARD") != "0":
                    print("agymr: AstrLink Guard is not cached. Magpie will use rules while "
                          "it downloads the model.", file=sys.stderr)
            except OSError:
                self.server_close()
                raise

    def server_close(self):
        super().server_close()
        if self.engine:
            self.engine.close()
            self.engine = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}/{self.token}"

    def key_for_model(self, model: Optional[str]) -> Optional[str]:
        if is_carbon_model(model):
            return getattr(self, "carbon_key", None)
        if is_neon_model(model):
            return getattr(self, "neon_key", None)
        return None


class _Handler(BaseHTTPRequestHandler):
    server: RetryGateway

    def log_message(self, *args):
        pass  # The request path contains the per-session token.

    def do_POST(self):
        self.mask = None
        try:
            self._serve()
        finally:
            if isinstance(self.mask, magpie.Response):
                self.mask.close()

    def do_GET(self):
        self._serve()

    def _serve(self):
        prefix = "/" + self.server.token + "/"
        if not self.path.startswith(prefix):
            self.send_error(404)
            return
        path = self.path[len(prefix) - 1:]
        if (self.command == "GET" and self.server.catalog is not None
                and path.partition("?")[0] in ("/v1beta/models", "/v1/models")):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(self.server.catalog)))
            self.end_headers()
            self.wfile.write(self.server.catalog)
            return
        try:
            body = self._request_body()
        except ValueError:
            self.send_error(400, "Invalid request body framing")
            return
        self.mask = None
        mask_key = self.server.mask_key if self.command == "POST" else None
        omitted_images = self.server.omitted_images if self.command == "POST" else None
        excluded_headers = {"host", "content-length"}
        if mask_key or omitted_images:
            encoding = self.headers.get("Content-Encoding", "identity").lower()
            if encoding == "gzip":
                try:
                    body = gzip.decompress(body)
                except (OSError, EOFError, zlib.error):
                    self.send_error(400, "Invalid gzip request body")
                    return
                excluded_headers.add("content-encoding")
            elif encoding != "identity":
                self.send_error(415, "Unsupported request encoding for masking")
                return
        try:
            payload = json.loads(body) if body else {}
        except (ValueError, UnicodeError):
            if mask_key or omitted_images:
                self.send_error(400, "Expected JSON request body for masking")
                return
            payload = {}

        if (mask_key or omitted_images) and not isinstance(payload, dict):
            self.send_error(400, "Expected JSON object for masking")
            return
        changed = False
        if omitted_images:
            try:
                changed = masking.omit_images(payload, omitted_images)
            except (TypeError, ValueError):
                self.send_error(400, "Cannot check image exclusions in request")
                return
        target_model = _extract_request_model(path, payload)
        # agy 1.6.4 emits low, medium and high explicitly, but drops xhigh
        # from the OpenAI stream after removing the Neon model suffix.
        if (self.command == "POST" and path.partition("?")[0] == "/v1/chat/completions"
                and target_model == AGY_NEON_MODEL and payload.get("stream") is True
                and "reasoning_effort" not in payload and self.server.neon_xhigh):
            payload["reasoning_effort"] = "xhigh"
            changed = True
        if self.server.map_carbon and self.command == "POST":
            if isinstance(payload, dict):
                changed = _apply_vertex_carbon_effort(path, payload, target_model) or changed
            path = _VERTEX_CARBON_PATH.sub(r"\g<1>\g<2>", path)
            if (path.partition("?")[0] == "/v1/chat/completions" and isinstance(payload, dict)
                    and isinstance(payload.get("model"), str)):
                normalized_model = normalize_carbon_model(payload["model"])
                if normalized_model != payload["model"]:
                    payload["model"] = normalized_model
                    changed = True
                    target_model = normalized_model

        if mask_key and body:
            # Dropped log excerpts produce no reversible aliases. Re-encode even
            # when the masker finds nothing else in the request.
            changed = masking.redact_blocked_details(payload) or changed
            count_tokens = ":countTokens" in path
            if engine := getattr(self.server, "engine", None):
                try:
                    self.mask = engine.mask(payload)
                except OSError:
                    self.send_error(503, "Local Magpie filter failed")
                    return
                if self.mask and not count_tokens:
                    masking.add_hint(payload)
            else:
                mask = masking.Masking(mask_key)
                if mask.request(payload, count_tokens=count_tokens):
                    self.mask = mask
            changed = changed or self.mask is not None
        if changed:
            body = json.dumps(payload).encode("utf-8")
        if self.server.retry_enabled or self.mask:
            excluded_headers.add("accept-encoding")
        headers = {k: v for k, v in _end_to_end_headers(self.headers) if k.lower() not in excluded_headers}
        if self.server.retry_enabled or self.mask:
            headers["Accept-Encoding"] = "identity"

        routed_key = (
            self.server.key_for_model(target_model)
            if hasattr(self.server, "key_for_model")
            else (
                getattr(self.server, "carbon_key", None)
                if is_carbon_model(target_model)
                else getattr(self.server, "neon_key", None)
                if is_neon_model(target_model)
                else None
            )
        )
        if routed_key:
            _apply_api_key(headers, routed_key)

        request = Request(self.server.base_url + path, body if self.command == "POST" else None,
                          headers, method=self.command)
        self.vertex_stream = ":streamGenerateContent" in path
        self.stream = (isinstance(payload, dict) and payload.get("stream") is True) or self.vertex_stream
        self.sent_headers = False
        self.forwarding = False
        self.disconnected = threading.Event()
        self.started = time.monotonic()
        self.request_id = secrets.token_hex(6)
        self.attempts = 0
        self.backoff_s = 0.0
        self.backoff_started = None
        self.turn_summary = _turn_summary(payload) if self.server.retry_log else {}
        self.heartbeat = None
        if self.stream and self.server.retry_enabled:
            self.finished = threading.Event()
            self.heartbeat = threading.Thread(target=self._keep_alive, daemon=True)
            self.heartbeat.start()
        try:
            self._run_attempts(request)
        finally:
            self._stop_heartbeat()

    def _log(self, event, **fields):
        if self.server.retry_log:
            now = time.monotonic()
            waiting = now - self.backoff_started if self.backoff_started is not None else 0
            _log_event(self.server.retry_log, port=self.server.server_port, request=self.request_id,
                       stream=self.stream, event=event, attempt=self.attempts,
                       elapsed_s=round(now - self.started, 3),
                       backoff_s=round(self.backoff_s + waiting, 3), **fields)

    def _keep_alive(self):
        # One downstream SSE stream spans every attempt and backoff.
        while not self.finished.wait(_HEARTBEAT_INTERVAL):
            if self.server.stopped.is_set():
                return
            try:
                self._start(200, {"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
                self.wfile.write(b": agymr waiting\n\n")
            except OSError:
                self.disconnected.set()
                return

    def _stop_heartbeat(self):
        # Transfer exclusive ownership of headers and body back to the handler.
        if self.heartbeat is not None:
            self.finished.set()
            self.heartbeat.join()
            self.heartbeat = None

    def _run_attempts(self, request):
        try:
            if not self.server.retry_enabled:
                with _open(self.server.opener, request, _PASSTHROUGH_SOCKET_TIMEOUT) as response:
                    if self.mask and response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise OSError("Unsupported upstream encoding for masking")
                    self._forward_response(response)
                return
            interval = self.server.retry_interval
            previous = None
            consecutive = 0
            while not self.server.stopped.is_set() and not self.disconnected.is_set():
                self.attempts += 1
                attempt = _Attempt(request)
                try:
                    self._log("attempt", phase="headers", timeout_s=self.server.attempt_timeout)
                    start = time.monotonic()
                    reason = self._read_attempt(attempt, start)
                    if self.disconnected.is_set() or self.server.stopped.is_set():
                        break
                    if reason is None:
                        self._stop_heartbeat()
                        if self.disconnected.is_set():
                            break
                        self._forward_response(attempt.response, attempt.body)
                        failed = attempt.status >= 400 or attempt.progress.terminal
                        self._log("terminal_error" if failed else "complete",
                                  status=attempt.status, duration_s=round(attempt.completed_at - start, 3),
                                  sse_events=attempt.progress.events)
                        return
                    header = attempt.response.headers.get("Retry-After") if attempt.response is not None else None
                    # A server minimum applies only to this retry, never to the next failure.
                    wait = _retry_seconds(header, interval)
                    consecutive = consecutive + 1 if previous == reason else 1
                    previous = reason
                    self._log("retry", phase=attempt.phase, status=attempt.status, reason=reason,
                              wait_source="retry_after" if wait > interval else "interval",
                              duration_s=round(time.monotonic() - start, 3), wait_s=wait,
                              consecutive=consecutive, sse_events=attempt.progress.events,
                              **(self.turn_summary if reason == "model_turn" else {}))
                finally:
                    attempt.close()
                self.backoff_started = time.monotonic()
                resume = self._wait_for_retry(wait)
                self.backoff_s += time.monotonic() - self.backoff_started
                self.backoff_started = None
                if not resume:
                    break
            self._log("cancelled")
        except (OSError, http.client.HTTPException):
            self._stop_heartbeat()
            self._log("cancelled" if self.forwarding or self.disconnected.is_set() else "transport_error")
            if self.forwarding or self.disconnected.is_set():
                return
            with suppress(OSError):
                if self.sent_headers:
                    self._stream_error(502, "Could not complete the upstream gateway request")
                else:
                    self.send_error(502, "Could not complete the upstream gateway request")

    def _read_attempt(self, attempt, start):
        timeout = self.server.attempt_timeout
        deadline = start + timeout
        progress = start + _PROGRESS_INTERVAL
        # A blocking resolver or a slow trickle can outlive a socket timeout.
        # A late worker only owns its own spool and cannot write to the client.
        threading.Thread(target=attempt.read, args=(self.server.opener, timeout, bool(self.mask)),
                         daemon=True).start()
        with selectors.DefaultSelector() as selector:
            selector.register(self.connection, selectors.EVENT_READ)
            while not attempt.done.is_set():
                now = time.monotonic()
                if self.server.stopped.is_set() or self.disconnected.is_set() or selector.select(0):
                    self.disconnected.set()
                    return None
                if now >= deadline:
                    return "attempt_timeout"
                if now >= progress:
                    last = attempt.progress.updated
                    self._log("waiting", phase=attempt.phase, status=attempt.status,
                              duration_s=round(now - start, 3), sse_events=attempt.progress.events,
                              idle_s=round(max(0, now - last), 3) if last is not None else None)
                    progress = now + _PROGRESS_INTERVAL
                attempt.done.wait(min(.25, deadline - now, progress - now))
        if attempt.completed_at > deadline:
            return "attempt_timeout"
        if attempt.error is not None:
            reason = _retry_cause(attempt.error)
            if reason is None:
                raise attempt.error
            return reason
        return attempt.retry

    def _request_body(self) -> bytes:
        encoding = self.headers.get("Transfer-Encoding", "").lower()
        if not encoding:
            size = int(self.headers.get("Content-Length", 0))
            if size < 0:
                raise ValueError
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError
            return body
        if encoding != "chunked" or "Content-Length" in self.headers:
            raise ValueError
        body = bytearray()
        while True:
            line = self.rfile.readline(8192)
            if not line.endswith(b"\r\n"):
                raise ValueError
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size < 0:
                raise ValueError
            if size == 0:
                while True:
                    trailer = self.rfile.readline(8192)
                    if not trailer.endswith(b"\r\n"):
                        raise ValueError
                    if trailer == b"\r\n":
                        return bytes(body)
            body.extend(self.rfile.read(size))
            if self.rfile.read(2) != b"\r\n":
                raise ValueError

    def _start(self, status, headers, *, reason: Optional[str] = None, preserve_length: bool = False):
        if self.sent_headers:
            return
        self.send_response_only(status, reason)
        for key, value in _end_to_end_headers(headers):
            if preserve_length or key.lower() != "content-length":
                self.send_header(key, value)
        self.end_headers()
        self.sent_headers = True

    def _forward_response(self, response, staged=None) -> None:
        status = response.getcode()
        stream = response.headers.get_content_type() == "text/event-stream" and status < 400
        source = response if staged is None else staged
        if staged is not None:
            staged.seek(0)
        if self.sent_headers and not stream:
            # Heartbeats already committed a 200. Report a terminal gateway error in-band.
            prefix = source.read(_PROBE_LIMIT)
            if self.mask:
                prefix = self.mask.response(prefix)
            self._stream_error(status, f"Gateway returned HTTP {status}: {prefix.decode(errors='replace')}")
            return
        if self.mask and not stream:
            restored = self.mask.response(source.read())
        self._start(
            status, response.headers, reason=response.reason,
            preserve_length=not self.mask and not (stream and staged is not None)
            and "Transfer-Encoding" not in response.headers,
        )
        self.forwarding = True
        if self.mask:
            if stream:
                self.wfile.writelines(self.mask.stream(source))
            else:
                self.wfile.write(restored)
        else:
            while chunk := source.read1(64 * 1024):
                self.wfile.write(chunk)

    def _stream_error(self, status, message):
        error = {"error": {"message": message, "code": status}}
        self.wfile.write(b"event: error\ndata: " + json.dumps(error).encode() + b"\n\n")

    def _wait_for_retry(self, delay: float) -> bool:
        start = time.monotonic()
        deadline = start + delay
        progress = start + _PROGRESS_INTERVAL
        with selectors.DefaultSelector() as selector:
            # This is a single-request HTTP/1.0 connection. Any readability
            # after the request body means EOF or a client no longer waiting.
            selector.register(self.connection, selectors.EVENT_READ)
            while not self.server.stopped.is_set() and not self.disconnected.is_set():
                now = time.monotonic()
                if selector.select(max(0, min(deadline - now, progress - now, 5))):
                    return False
                now = time.monotonic()
                if now >= deadline:
                    return True
                if now >= progress:
                    self._log("backoff", remaining_s=round(deadline - now, 3))
                    progress = now + _PROGRESS_INTERVAL
        return False


def _run_proxy(*, map_carbon: bool = False) -> int:
    # The control pipe closes on agy exit, including when it is killed. Keeping
    # agy as the foreground process preserves TUI job control and exit status.
    with RetryGateway(os.environ, map_carbon=map_carbon) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
        thread.start()
        try:
            print(server.url, flush=True)
            sys.stdout.close()
            sys.stdin.buffer.read()
        finally:
            server.stopped.set()
            server.shutdown()
            thread.join()
    return 0


def launch_with_retry(
    cmd: list,
    env: dict,
    *,
    map_carbon: bool = False,
    model_keys: Optional[Dict[str, str]] = None,
) -> int:
    posix = os.name == "posix"
    proxy_command = [sys.executable, str(Path(__file__))]
    if map_carbon:
        proxy_command.append("--map-carbon")
    proxy_env = dict(env)
    proxy_env.pop(PROXY_CARBON_KEY_ENV, None)
    proxy_env.pop(PROXY_NEON_KEY_ENV, None)
    if model_keys:
        if model_keys.get("carbon"):
            proxy_env[PROXY_CARBON_KEY_ENV] = model_keys["carbon"]
        if model_keys.get("neon"):
            proxy_env[PROXY_NEON_KEY_ENV] = model_keys["neon"]

    with subprocess.Popen(
        proxy_command, env=proxy_env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, start_new_session=posix, text=True,
    ) as proxy:
        with proxy.stdout:
            url = proxy.stdout.readline().strip()
        if not url:
            raise OSError("ModelRouter proxy failed to start")
        child_env = {**env, "AGY_LLM_GATEWAY_URL": url}
        # An explicit CSV disables agy's discovery of the labeled catalog.
        if needs_model_catalog(env.get("AGY_LLM_GATEWAY_MODELS", "")):
            child_env.pop("AGY_LLM_GATEWAY_MODELS")
        child_env.pop(PROXY_CARBON_KEY_ENV, None)
        child_env.pop(PROXY_NEON_KEY_ENV, None)
        try:
            if posix:
                os.set_inheritable(proxy.stdin.fileno(), True)
                os.execvpe(cmd[0], cmd, child_env)
            return subprocess.call(cmd, env=child_env)
        finally:
            proxy.stdin.close()


if __name__ == "__main__":
    try:
        sys.exit(_run_proxy(map_carbon="--map-carbon" in sys.argv[1:]))
    except (OSError, ValueError) as exc:
        sys.exit(f"agymr: retry gateway: {exc}")
