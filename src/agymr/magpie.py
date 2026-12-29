"""Private, local stdio bridge to Magpie's actual masker and response writer."""

from __future__ import annotations

import base64
from contextlib import AbstractContextManager, suppress
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import threading

BINARY = Path(__file__).resolve().parent / "vendor/filter-linux-amd64"
SUPPORTED = sys.platform == "linux" and platform.machine().lower() in {"x86_64", "amd64"}
# Magpie v0.1.6009, internal/pii/astrlink.go. Only reuse verified public
# weights. Never open codexmr settings, providers, keys or inference history.
_GUARD = Path("magpie/astrlink-guard/7216b6a3b897")
_WEIGHTS = {
    "model_int8.onnx": "0a070d3113615e33ba3b84d6bd486f663a377c04c4b056e7381732179f51832a",
    "model_int8.onnx_data": "0ba34216ceead01e0ae2dfd8e46d52b67e7aee80b04f722d9b758613a91c0067",
    "tokenizer.json": "0cf3b235ef125658015a6c8026a5fe6f28088bf825101a990ec18a10200feef4",
}


def _paths(env):
    home = Path(env.get("HOME") or Path.home())
    cache = Path(env.get("XDG_CACHE_HOME") or home / ".cache") / "agymr"
    data = Path(env.get("XDG_DATA_HOME") or home / ".local/share")
    codex = Path(env.get("CODEXMR_PREFIX") or data / "codexmr")
    return cache.resolve(), codex.expanduser() / "cache"


def _available(path):
    return all((path / _GUARD / name).is_file() for name in _WEIGHTS)


def _user_prompt(payload):
    """agy wraps the current prompt in XML and appends volatile workspace metadata."""
    messages = payload.get("messages") or payload.get("contents")
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        return ""
    last = messages[-1]
    if last.get("role") != "user":
        return ""
    parts = last.get("parts") or last.get("content")
    if isinstance(parts, list):
        parts = next((p.get("text") for p in parts if isinstance(p, dict) and p.get("text")), None)
    if isinstance(parts, str) and parts.startswith("<USER_REQUEST>"):
        return parts[len("<USER_REQUEST>"):].partition("</USER_REQUEST>")[0].strip()
    return ""


def _decode_tool_arguments(payload):
    """Expose escaped literals inside OpenAI's nested JSON to Magpie's text matcher."""
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        functions = [message.get("function_call")]
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            functions.extend(c.get("function") for c in calls if isinstance(c, dict))
        for function in functions:
            if not isinstance(function, dict):
                continue
            args = function.get("arguments")
            if not isinstance(args, str) or (r"\u" not in args and r"\/" not in args):
                continue
            try:
                obj = json.loads(args)
            except ValueError:
                continue
            if isinstance(obj, dict):
                function["arguments"] = json.dumps(obj, ensure_ascii=False)


def describe(env):
    if not SUPPORTED:
        return "Python rules (Magpie requires Linux x86-64)"
    if not os.access(BINARY, os.X_OK):
        return "Magpie unavailable (worker missing or not executable)"
    if env.get("AGYMR_GUARD") == "0":
        return "Magpie (rules only)"
    state = "available" if any(_available(p) for p in _paths(env)) else "pending download"
    return f"Magpie + AstrLink Guard ({state})"


def _prepare(cache, source):
    """Seed an independent cache. Magpie downloads missing files on a live request."""
    if not _available(source) and not _available(cache):
        return False
    dest = cache / _GUARD
    dest.mkdir(parents=True, mode=0o700, exist_ok=True)
    for name, digest in _WEIGHTS.items():
        target = dest / name
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            continue
        data = (source / _GUARD / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise OSError("Invalid AstrLink Guard weights")
        with tempfile.NamedTemporaryFile(dir=dest, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, target)
    return True


class Engine(AbstractContextManager):
    """The worker owns all sensitive mappings. Only this launch shares its memory."""

    def __init__(self, env, *, offline=False):
        self.lock = threading.Lock()
        self.model_running = False
        self.unread = 0
        cache, source = _paths(env)
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        enabled = env.get("AGYMR_GUARD") != "0"
        self.cached = enabled and _prepare(cache, source)
        self.home = tempfile.TemporaryDirectory(prefix="agymr-filter-")
        try:
            self.process = subprocess.Popen(
                [str(BINARY)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd=self.home.name, umask=0o077,
                env={"HOME": self.home.name, "XDG_CACHE_HOME": str(cache),
                     "AGYMR_GUARD": "1" if enabled and (self.cached or not offline) else "0"},
            )
        except BaseException:
            self.home.cleanup()
            raise

    def call(self, **command):
        with self.lock:
            try:
                self.process.stdin.write(json.dumps(command, separators=(",", ":")).encode() + b"\n")
                self.process.stdin.flush()
                result = json.loads(self.process.stdout.readline())
            except (ValueError, OSError):
                raise OSError("Magpie filter unavailable") from None
            if result.get("blocked"):
                raise OSError("Magpie refused the response")
            return result

    def mask(self, payload):
        _decode_tool_arguments(payload)
        result = self.call(body=payload, focus=_user_prompt(payload))
        self.model_running = result.get("model", False)
        self.found_by_model = result.get("found", False)
        self.unread = result.get("unread", 0)
        if "id" not in result:
            return None
        payload.clear()
        payload.update(result["body"])
        return Response(self, result["id"])

    def close(self):
        with self.lock:
            with suppress(OSError):
                self.process.stdin.close()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process.stdout.close()
            self.home.cleanup()

    def __exit__(self, *args):
        self.close()


class Response:
    """Route each response back to its own Magpie writer, even for interleaved SSE."""

    def __init__(self, engine, ident):
        self.engine = engine
        self.ident = ident

    def _write(self, data, *, stream=False, end=False):
        result = self.engine.call(id=self.ident, chunk=base64.b64encode(data).decode("ascii"),
                                  stream=stream, end=end)
        if end:
            self.ident = None
        return base64.b64decode(result.get("chunk", ""), validate=True)

    def response(self, data):
        return self._write(data, end=True)

    def stream(self, lines):
        # A read1() never waits for a full buffer on a live HTTP connection.
        # The Magpie writer handles splits inside UTF-8, JSON and placeholders.
        while chunk := lines.read1(64 * 1024):
            if restored := self._write(chunk, stream=True):
                yield restored
        yield self._write(b"", stream=True, end=True)

    def close(self):
        if self.ident is not None:
            with suppress(OSError):
                self._write(b"", end=True)


def check(active, removed):
    """Exercise Magpie's rules separately from inference so the word list stays offline."""
    placeholder = re.compile(r"\{\{[A-Z][A-Z0-9_]*_[a-z0-9]+\}\}")
    with Engine(dict(os.environ, AGYMR_GUARD="0"), offline=True) as engine:
        for start in range(0, len(active), 150):
            words = active[start:start + 150]
            text = "\n".join(words)
            body = {"messages": [{"role": "user", "content": text}]}
            response = engine.mask(body)
            masked = body["messages"][0]["content"].splitlines()
            if not response or len(masked) != len(words) or not all(map(placeholder.fullmatch, masked)):
                return False
            restored = json.loads(response.response(json.dumps(body).encode()))
            if restored["messages"][0]["content"] != text:
                return False
        if engine.mask({"messages": [{"role": "user", "content": "\n".join(removed)}]}):
            return False

    if os.environ.get("AGYMR_GUARD") == "0":
        return True
    with Engine(os.environ, offline=True) as engine:
        if not engine.cached:
            print("AstrLink Guard is not cached. Only the rules were checked.")
            return True
        # This sentence has no assignment, URL or token prefix for the rules.
        text = "The password for my database is CanaryFalcon82! and the username is local."
        body = {"contents": [{"parts": [{"text": text}]}]}
        response = engine.mask(body)
        if not response or not engine.found_by_model or "CanaryFalcon82!" in str(body):
            return False
        restored = json.loads(response.response(json.dumps(body).encode()))
        if restored["contents"][0]["parts"][0]["text"] != text:
            return False
        print("AstrLink Guard contextual masking and restoration passed")
        return True
