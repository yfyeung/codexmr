"""Private, per-launch pipe to the local Responses masker and stream writer."""

import base64
from contextlib import AbstractContextManager, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading

from . import rules, wordlist

BINARY = Path(__file__).resolve().parent / "vendor/filter-linux-amd64"
_GUARD = Path("magpie/astrlink-guard/7216b6a3b897")
_WEIGHTS = {
    "model_int8.onnx": "0a070d3113615e33ba3b84d6bd486f663a377c04c4b056e7381732179f51832a",
    "model_int8.onnx_data": "0ba34216ceead01e0ae2dfd8e46d52b67e7aee80b04f722d9b758613a91c0067",
    "tokenizer.json": "0cf3b235ef125658015a6c8026a5fe6f28088bf825101a990ec18a10200feef4",
}


def _cached(cache):
    files = [(cache / _GUARD / name, digest) for name, digest in _WEIGHTS.items()]
    if not all(path.is_file() for path, _ in files):
        return False
    for path, expected in files:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise OSError("Invalid cached AstrLink Guard model")
    return True


def _user_prompt(payload):
    """Give the current user text priority within the optional model's budget."""
    items = payload.get("input")
    if not isinstance(items, list) or not items:
        return ""
    last = items[-1]
    if not isinstance(last, dict) or last.get("role") != "user":
        return ""
    content = last.get("content")
    if isinstance(content, list):
        return "\n".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return content if isinstance(content, str) else ""


def _decode_tool_arguments(payload):
    """Unescape nested Responses arguments before matching the literal text."""
    items = payload.get("input")
    if not isinstance(items, list):
        return
    for call in items:
        if not isinstance(call, dict) or call.get("type") != "function_call":
            continue
        if "encrypted_content" in call or "signature" in call:
            continue
        args = call.get("arguments")
        if not isinstance(args, str) or (r"\u" not in args and r"\/" not in args):
            continue
        try:
            obj = json.loads(args)
        except ValueError:
            continue
        if isinstance(obj, dict):
            call["arguments"] = json.dumps(obj, ensure_ascii=False)


class Engine(AbstractContextManager):
    """One worker per session. ModelRouter keys never reach this process."""

    def __init__(self, root: Path, settings: dict, *, offline=False):
        self.lock = threading.Lock()
        self.process = None
        self.cached = self.model_running = self.found_by_model = False
        self.unread = 0
        if not settings.get("redact", True):
            return
        cfg = rules.effective(settings)
        cache = Path(root).resolve() / "cache"
        enabled = os.environ.get("CODEXMR_GUARD") != "0" and not settings.get("redactModelOff")
        self.cached = enabled and _cached(cache)
        cfg["redactModelOff"] = not enabled or (offline and not self.cached)
        self.home = tempfile.TemporaryDirectory(prefix="codexmr-filter-")
        try:
            self.process = subprocess.Popen(
                [str(BINARY)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd=self.home.name, umask=0o077,
                env={"HOME": self.home.name, "XDG_CACHE_HOME": str(cache)},
            )
            self.call(**cfg)
        except BaseException:
            if self.process is None:
                self.home.cleanup()
            else:
                self.close()
            raise

    def call(self, **command):
        with self.lock:
            try:
                self.process.stdin.write(json.dumps(command, separators=(",", ":")).encode() + b"\n")
                self.process.stdin.flush()
                result = json.loads(self.process.stdout.readline())
            except (ValueError, OSError):
                raise OSError("Local masking worker unavailable") from None
            if result.get("blocked"):
                raise OSError("Local masking policy blocked the request or response")
            return result

    def mask(self, payload: dict):
        if self.process is None:
            return None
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
            if self.process is None or self.process.stdout.closed:
                return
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


def check(root: Path, workbook=None) -> bool:
    """Check only the shipped rules. No API keys, model downloads or raw terms."""
    active, removed = wordlist.load(Path(workbook) if workbook is not None else None)
    clipped = {"sample.alibaba-inc.c", "sample.alibaba-inc.co", "sample.aliyuncs.ne",
               "amf.thedevlabel.sit"}
    for word in active:
        host, _, suffix = word.rpartition(".")
        if "/" not in host and suffix.lower() in {"com", "net", "org", "cn", "site"}:
            clipped.update(host + "." + suffix[:i] for i in range(1, len(suffix)))
    probes = active + sorted(clipped) + ["secret-" + "Ab12" * 5]
    placeholder = re.compile(r"\{\{[A-Z][A-Z0-9_]*_[a-z0-9]+\}\}")
    with Engine(root, {"redactModelOff": True}, offline=True) as engine:
        for start in range(0, len(probes), 150):
            words = probes[start:start + 150]
            text = "\n".join(words)
            body = {"input": [{"type": "function_call_output", "call_id": "test", "output": text}]}
            response = engine.mask(body)
            masked = body["input"][0]["output"].splitlines()
            if not response or len(masked) != len(words) or not all(map(placeholder.fullmatch, masked)):
                return False
            restored = json.loads(response.response(json.dumps(body).encode()))
            if restored["input"][0]["output"] != text:
                return False
        if engine.mask({"input": "\n".join(removed)}):
            return False
    print(f"Local masking check passed ({len(active)} matches, {len(removed)} exceptions, "
          f"{len(clipped)} clipped hosts, secret IDs)")
    return True
