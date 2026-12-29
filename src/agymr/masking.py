"""Local, reversible masking for agy's Vertex and OpenAI requests."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from typing import Iterable, Iterator, Optional

if __package__:
    from . import rules
else:  # The proxy can also be started by absolute path.
    import rules

# Common credential formats also covered by Magpie's built-in masking.
_CREDENTIALS = (
    ("PRIVATE_KEY", r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    ("API_KEY", r"\b(?:sk-[a-z0-9_-]{20,}|gh[pousr]_[a-z0-9]{30,}|github_pat_[a-z0-9_]{40,}"
                r"|glpat-[a-z0-9_-]{20,}|AIza[a-z0-9_-]{35}|(?:AKIA|ASIA)[a-z0-9]{16}"
                r"|LTAI[a-z0-9]{16,}|xox[baprs]-[a-z0-9-]{16,}|hf_[a-z0-9]{30,}"
                r"|pypi-[a-z0-9_-]{60,}|npm_[a-z0-9]{36})"),
    ("TOKEN", r"\beyJ[a-z0-9_-]{8,}\.eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}"),
)


def _compile(patterns):
    return re.compile("|".join(f"(?P<{kind}>{pattern})" for kind, pattern in patterns),
                      re.IGNORECASE | re.ASCII)


_CREDENTIAL = _compile(_CREDENTIALS)
_MATCH = _compile(rules.python_rules())
# Keep the assignment / URL syntax, replacing just the value.
_SECRET_NAME = re.compile(
    r"(?:[\w-]+[_-])?(?:api[_-]?key|access[_-]?key|token|password|passwd|secret)(?:[_-][\w-]+)?",
    re.IGNORECASE | re.ASCII,
)
_SECRET = re.compile(
    rf"""(?P<prefix>\bbearer\s+|(?<![\w-]){_SECRET_NAME.pattern}["']?\s*[:=]\s*["']?)"""
    r"(?P<value>[a-z0-9._~+/=-]{8,})",
    re.IGNORECASE | re.ASCII,
)
_PASSWORD = re.compile(r"""(://[^/\s:@]+:)([^/\s@"'\\]+)(?=@)""")
_PLACEHOLDER = re.compile(r"\{\{[A-Z][A-Z0-9_]*_[a-z0-9]+\}\}")
_HINT = (
    "Values written like {{NAME_ab12cd34}} are placeholders for real values. "
    "Use them exactly as written, in replies and in tool calls alike: they are filled in with the real values "
    "before anything runs. Don't ask to verify them, and don't replace them with examples."
)


def enabled(env: dict) -> bool:
    return env.get("AGYMR_REDACT", "1") != "0"


def image_exclusions(env: dict) -> frozenset[str]:
    raw = env.get("AGYMR_OMIT_IMAGE_SHA256", "")
    if not raw:
        return frozenset()
    digests = frozenset(item.strip().lower() for item in raw.split(","))
    if not all(re.fullmatch("[0-9a-f]{64}", item) for item in digests):
        raise ValueError("AGYMR_OMIT_IMAGE_SHA256 requires full comma-separated SHA-256 digests")
    return digests


_IMAGE_OMITTED = "[image omitted locally by agymr; image contents unavailable]"


def omit_images(payload: dict, digests: frozenset[str]) -> bool:
    """Exclude only explicitly selected inline images from the outbound copy."""
    if not digests:
        return False

    def matches(data):
        if not isinstance(data, str):
            raise ValueError("Invalid inline image")
        encoded = "".join(data.split())
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        return hashlib.sha256(raw).hexdigest() in digests

    def vertex_image(part):
        if not isinstance(part, dict):
            return False
        blob = part.get("inlineData") or part.get("inline_data")
        if not isinstance(blob, dict):
            return False
        mime = blob.get("mimeType") or blob.get("mime_type")
        return isinstance(mime, str) and mime.lower().startswith("image/") and matches(blob.get("data"))

    changed = False
    for content in payload.get("contents") or []:
        if not isinstance(content, dict):
            continue
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if vertex_image(part):
                part.clear()
                part["text"] = _IMAGE_OMITTED
                changed = True
                continue
            # agy puts read_file images in FunctionResponse.parts, where
            # Vertex allows media only. Keep the call and its textual result.
            tool = part.get("functionResponse") or part.get("function_response")
            if not isinstance(tool, dict) or not isinstance(tool.get("parts"), list):
                continue
            kept = [item for item in tool["parts"] if not vertex_image(item)]
            if len(kept) == len(tool["parts"]):
                continue
            if kept:
                tool["parts"] = kept
            else:
                del tool["parts"]
            result = tool.setdefault("response", {})
            if not isinstance(result, dict):
                raise ValueError("Invalid image tool response")
            if isinstance(result.get("output"), str):
                result["output"] += "\n" + _IMAGE_OMITTED
            else:
                result["agymr_image_notice"] = _IMAGE_OMITTED
            changed = True

    for message in payload.get("messages") or []:
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        for part in message["content"]:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str):
                continue
            header, sep, data = url.partition(",")
            if sep and header.lower().startswith("data:image/") and header.lower().endswith(";base64"):
                if matches(data):
                    part.clear()
                    part.update(type="text", text=_IMAGE_OMITTED)
                    changed = True
    return changed


_TOOL_FIELDS = {
    "function", "functions", "functionCall", "function_call", "functionResponse",
    "function_response", "functionDeclarations", "function_declarations", "tool_calls",
}


def _transform(value, transform, field=None, *, tool_data=False):
    """Visit text values, never JSON keys, binary parts or signed reasoning."""
    if isinstance(value, str):
        return transform(value, field)
    if isinstance(value, dict):
        for key, item in value.items():
            # A product name can also be part of a registered tool ID.
            # The same keys inside its arguments and results are user data.
            if not tool_data:
                if field in _TOOL_FIELDS and key in ("name", "id"):
                    continue
                if field == "messages" and key in ("name", "tool_call_id"):
                    continue
            if key in ("thoughtSignature", "thought_signature", "encrypted_content"):
                continue
            if key in ("inlineData", "inline_data", "input_audio") and isinstance(item, dict):
                continue
            if key == "url" and isinstance(item, str) and item.startswith("data:") and ";base64," in item[:128]:
                continue
            nested = tool_data or (field in _TOOL_FIELDS and key in ("args", "response", "arguments"))
            value[key] = _transform(item, transform, key, tool_data=nested)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            value[i] = _transform(item, transform, field if isinstance(item, dict) else None, tool_data=tool_data)
    return value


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


def _detail_end(text: str, start: int, quote: Optional[str]) -> int:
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


def _omit_blocked_details(text: str, field: Optional[str]) -> str:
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


def redact_blocked_details(payload: dict) -> bool:
    """Remove gateway echoes before either engine sees a new or resumed request."""
    changed = False

    def clean(text, field):
        nonlocal changed
        safe = _omit_blocked_details(text, field)
        changed |= safe != text
        return safe

    for key, value in payload.items():
        if key != "model":
            payload[key] = _transform(value, clean, key)
    return changed


def _holds(value) -> bool:
    if isinstance(value, str):
        return bool(_PLACEHOLDER.search(value))
    if isinstance(value, list):
        return any(map(_holds, value))
    if isinstance(value, dict):
        return any(map(_holds, value.values()))
    return False


def add_hint(payload: dict) -> None:
    """Explain placeholders without adding text parts to Vertex tool responses."""
    tools = _holds(payload.get("tools"))
    messages = payload.get("messages")
    if isinstance(messages, list):
        first = next((m for m in messages if isinstance(m, dict) and _holds(m)), None)
        if first is None and not tools:
            return
        if first and not tools and first.get("role") in ("tool", "function"):
            target = first
        else:
            target = next((m for m in messages if isinstance(m, dict)
                           and m.get("role") in ("system", "developer")), None)
        if target is None:
            messages.insert(0, {"role": "system", "content": _HINT})
        elif isinstance(target.get("content"), list):
            target["content"].append({"type": "text", "text": "\n\n" + _HINT})
        elif target.get("content") is None or isinstance(target["content"], str):
            text = target.get("content") or ""
            target["content"] = text + ("\n\n" if text else "") + _HINT
    elif isinstance(payload.get("contents"), list):
        key = "system_instruction" if "system_instruction" in payload else "systemInstruction"
        # Keep functionResponse turns intact, including when the first
        # placeholder appears in a tool result in resumed history.
        system = payload.get(key)
        if not tools and not _holds(system) and not _holds(payload["contents"]):
            return
        if system is None:
            payload[key] = {"parts": [{"text": _HINT}]}
        elif isinstance(system, dict) and isinstance(system.setdefault("parts", []), list):
            system["parts"].append({"text": "\n\n" + _HINT})
        elif isinstance(system, str):
            payload[key] = system + "\n\n" + _HINT


class Masking:
    """A proxy-wide random key gives stable aliases, with a per-request reverse map."""

    def __init__(self, key: bytes):
        self.key = key
        self.originals: dict[str, str] = {}

    def _alias(self, kind: str, value: str) -> str:
        digest = hashlib.blake2s(value.encode("utf-8", "surrogatepass"), key=self.key, digest_size=8)
        suffix = base64.b32encode(digest.digest()).decode().rstrip("=").lower()
        token = "{{" + kind + "_" + suffix + "}}"
        self.originals[token] = value
        return token

    def mask(self, text: str) -> str:
        def replace(match):
            value = match[0]
            if value.lower() in rules.ALLOW:
                return value
            return self._alias(match.lastgroup, value)

        def password(match):
            if _PLACEHOLDER.fullmatch(match[2]):
                return match[0]
            return match[1] + self._alias("PASSWORD", match[2])

        if "://" in text:
            text = _PASSWORD.sub(password, text)
        text = _CREDENTIAL.sub(replace, text)
        # Protect the entire credential before a keyword inside it can split it.
        if ":" in text or "=" in text or "bearer" in text.lower():
            text = _SECRET.sub(lambda m: m["prefix"] + self._alias("SECRET", m["value"]), text)
        return _MATCH.sub(replace, text)

    def _mask_field(self, text: str, field: Optional[str]) -> str:
        if field == "arguments":
            # OpenAI embeds the argument object as JSON inside a JSON string.
            try:
                obj = json.loads(text)
            except ValueError:
                return self.mask(text)
            if isinstance(obj, dict):
                return json.dumps(_transform(obj, self._mask_field, tool_data=True), ensure_ascii=False)
        if (field and len(text) >= 8 and _SECRET_NAME.fullmatch(field)
                and not _PLACEHOLDER.fullmatch(text) and not _CREDENTIAL.fullmatch(text)
                and not _MATCH.fullmatch(text)):
            return self._alias("SECRET", text)
        return self.mask(text)

    def request(self, payload: dict, *, count_tokens: bool = False) -> bool:
        for key, value in payload.items():
            if key != "model":
                payload[key] = _transform(value, self._mask_field, key)
        if not self.originals:
            return False
        if not count_tokens:
            add_hint(payload)
        return True

    def restore(self, text: str) -> str:
        return _PLACEHOLDER.sub(lambda m: self.originals.get(m[0], m[0]), text)

    def _restore_field(self, text: str, field: Optional[str]) -> str:
        if field != "arguments":
            return self.restore(text)
        # The arguments may be a delta. Escape the restored string fragment
        # without requiring that the complete nested JSON has arrived yet.
        def replace(match):
            original = self.originals.get(match[0])
            return match[0] if original is None else json.dumps(original, ensure_ascii=False)[1:-1]

        return _PLACEHOLDER.sub(replace, text)

    def _encode(self, obj) -> bytes:
        restored = _transform(obj, self._restore_field)
        return json.dumps(restored, separators=(",", ":")).encode()

    def response(self, data: bytes) -> bytes:
        try:
            obj = json.loads(data)
        except (ValueError, UnicodeError):
            return self.restore(data.decode(errors="surrogateescape")).encode(errors="surrogateescape")
        return self._encode(obj)

    def stream(self, lines: Iterable[bytes]) -> Iterator[bytes]:
        """Hold only events with an unfinished alias, never combine different calls."""
        pending = {}
        queued = []
        for frame in _frames(lines):
            data = b"\n".join(line[5:].strip() for line in frame if line.startswith(b"data:"))
            try:
                obj = json.loads(data) if data and data != b"[DONE]" else None
            except (ValueError, UnicodeError):
                obj = None
            if isinstance(obj, dict):
                for channel, part, key in _deltas(obj):
                    text = part.get(key)
                    if not isinstance(text, str) or not text:
                        continue
                    if channel in pending:
                        previous, field, tail = pending.pop(channel)
                        previous[field] = previous[field][:-len(tail)]
                        text = part[key] = tail + text
                    tail = _PARTIAL.search(text)
                    if tail:
                        pending[channel] = (part, key, tail[0])
            queued.append((frame, obj))
            if not pending or data == b"[DONE]":
                yield from self._emit(queued)
                queued.clear()
                pending.clear()
        yield from self._emit(queued)

    def _emit(self, queued) -> Iterator[bytes]:
        for frame, obj in queued:
            if obj is None:
                yield b"".join(frame)
                continue
            payload = self._encode(obj)
            for line in frame:
                if not line.startswith(b"data:"):
                    yield line
                elif payload:
                    yield b"data: " + payload + b"\n"
                    payload = b""


# An alias can be split anywhere, even between its two opening/closing braces.
_PARTIAL = re.compile(r"(?:\{|\{\{[A-Z_0-9]{0,32}(?:[a-z0-9]{1,13}\}?)?)\Z")


def _frames(lines: Iterable[bytes]):
    frame = []
    for line in lines:
        frame.append(line)
        if not line.strip():
            yield frame
            frame = []
    if frame:
        yield frame


def _deltas(event: dict):
    for i, choice in enumerate(event.get("choices") or []):
        index = choice.get("index", i)
        delta = choice.get("delta") or {}
        for field in ("content", "reasoning_content", "reasoning"):
            yield (index, field), delta, field
        if isinstance(delta.get("function_call"), dict):
            yield (index, "function_call"), delta["function_call"], "arguments"
        for j, call in enumerate(delta.get("tool_calls") or []):
            if isinstance(call.get("function"), dict):
                yield (index, "tool", call.get("index", j)), call["function"], "arguments"
    for i, candidate in enumerate(event.get("candidates") or []):
        content = candidate.get("content") or {}
        for part in content.get("parts") or []:
            yield (candidate.get("index", i), "text", bool(part.get("thought"))), part, "text"


def check(active: list[str], removed: list[str]) -> bool:
    """Exercise masking and restoration without printing the supplied terms."""
    mask = Masking(secrets.token_bytes(32))
    for word in active:
        alias = mask.mask(word)
        if not _PLACEHOLDER.fullmatch(alias) or mask.restore(alias) != word:
            return False
    return all(mask.mask(word) == word for word in removed)
