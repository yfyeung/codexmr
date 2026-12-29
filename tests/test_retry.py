"""Exercise the HTTP bridge with in-memory HTTP messages and scripted upstreams."""

import base64
import gzip
import hashlib
import http.client
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import URLError

from agymr import cli, magpie, masking, retry


class Wire:
    def __init__(self, data):
        self.data = data

    def makefile(self, *args):
        return io.BytesIO(self.data)


class Client:
    def __init__(self, request):
        self.request = request
        self.reply = io.BytesIO()

    def makefile(self, *args):
        return io.BytesIO(self.request)

    def sendall(self, data):
        self.reply.write(data)


def upstream(status, body, content_type="application/json", extra=b"", *, declared_length=None):
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    length = len(body) if declared_length is None else declared_length
    headers = (f"HTTP/1.1 {status} Test\r\nContent-Type: {content_type}\r\n"
               f"Content-Length: {length}\r\n").encode()
    response = http.client.HTTPResponse(Wire(headers + extra + b"\r\n" + body))
    response.begin()
    return response


ROUTER_FAILOVER = {"routify_response": {"success": False, "status": 400,
                                        "error_message": "failover: non_2xx_status"}}
ROLE = b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n'
ANSWER = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
ACCOUNT_ERROR = b'event: error\ndata: {"error":{"code":"unsupported_account_type"}}\n\n'
TIMEOUT_MESSAGE = "⚠ The request timed out waiting for a response from the server. Please try again."
MODEL_TURN_MESSAGE = "Requests ending with a model turn are not supported."
MODEL_TURN_ERROR = {
    "routify_response": {
        "success": False, "status": 400, "resource_name": "gemini-4-carbon",
        "error_source": "CLIENT_ERROR", "error_message": "UPSTREAM_PARAMETER_ILLEGAL",
        "ak_quota": {"status": "NORMAL", "rpm_limit": 60, "current_rpm": 3},
    },
    "suitable_provider_error": {"error": {"message": MODEL_TURN_MESSAGE, "type": "upstream_error"}},
}


class TestRetryGateway(unittest.TestCase):
    def setUp(self):
        self.server = SimpleNamespace(token="session", base_url="https://gateway.example/openai",
                                      opener=Mock(), stopped=threading.Event(),
                                      map_carbon=False, retry_enabled=True,
                                      attempt_timeout=retry.attempt_timeout({}), retry_interval=1.0,
                                      retry_log=None, server_port=1234,
                                      catalog=None, neon_xhigh=False,
                                      carbon_key=None, neon_key=None, mask_key=b"test",
                                      omitted_images=frozenset())

    def get(self, path):
        client = Client(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        with patch.object(retry.selectors, "DefaultSelector") as selector:
            selector.return_value.__enter__.return_value.select.return_value = []
            retry._Handler(client, ("localhost", 0), self.server)
        response = http.client.HTTPResponse(Wire(client.reply.getvalue()))
        response.begin()
        self.addCleanup(response.close)
        return response

    def test_discovery_uses_native_labels_and_ids_locally_for_both_protocols(self):
        env = cli.build_agy_env({"AGYMR_REDACT": "0"}, api_key="local-test")
        with retry.RetryGateway(env) as gateway:
            self.server.catalog = gateway.catalog
        for path in ("/v1beta/models?pageSize=1000", "/v1/models"):
            with self.subTest(path=path):
                reply = self.get("/session" + path)
                self.assertEqual(reply.status, 200)
                models = json.load(reply)["models"]
                self.assertEqual([m["name"] for m in models],
                                 ["models/" + m for m in cli.DEFAULT_MODELS.split(",")])
                self.assertEqual([m["displayName"] for m in models if "displayName" in m],
                                 [f"Vertex AI Gemini 4 Carbon ({e})" for e in ("High", "Medium", "Low")])
        self.assertEqual(self.get("/wrong/v1/models").status, 404)
        self.server.opener.open.assert_not_called()

    def test_custom_catalog_preserves_order_and_does_not_intercept_detail_requests(self):
        env = cli.build_agy_env({"AGYMR_REDACT": "0", "AGYMR_MODELS": "a,vertex_ai.gemini-4-carbon-low,b"},
                                api_key="local-test")
        with retry.RetryGateway(env) as gateway:
            self.server.catalog = gateway.catalog
        self.assertEqual(json.load(self.get("/session/v1/models"))["models"], [
            {"name": "models/a"},
            {"name": "models/vertex_ai.gemini-4-carbon-low", "displayName": "Vertex AI Gemini 4 Carbon (Low)"},
            {"name": "models/b"},
        ])
        self.server.opener.open.return_value = upstream(200, {"name": "models/a"})
        self.assertEqual(json.load(self.get("/session/v1beta/models/a")), {"name": "models/a"})
        self.server.opener.open.assert_called_once()

    def post(self, responses, *, stream=True, chunked=False, path="/v1/chat/completions",
             payload=None, request_headers=b"", raw_body=None):
        self.server.opener.open.side_effect = responses
        if payload is None:
            payload = {"messages": [{"role": "user", "content": "hi"}], "stream": stream}
        self.body = json.dumps(payload).encode() if raw_body is None else raw_body
        headers = (f"POST /session{path} HTTP/1.1\r\nHost: localhost\r\n"
                   "Authorization: Bearer test\r\nContent-Type: application/json\r\n").encode()
        if chunked:
            body = f"{len(self.body):x}\r\n".encode() + self.body + b"\r\n0\r\n\r\n"
            headers += b"Transfer-Encoding: chunked\r\n"
        else:
            body = self.body
            headers += f"Content-Length: {len(body)}\r\n".encode()
        self.client = Client(headers + request_headers + b"\r\n" + body)
        with patch.object(retry.selectors, "DefaultSelector") as selector:
            selector.return_value.__enter__.return_value.select.return_value = []
            retry._Handler(self.client, ("localhost", 0), self.server)
        response = http.client.HTTPResponse(Wire(self.client.reply.getvalue()))
        response.begin()
        self.addCleanup(response.close)
        return response

    def test_masked_openai_retry_keeps_key_and_restores_only_successful_tool_call(self):
        self.server.map_carbon = True
        self.server.carbon_key = "omni-key"
        host = "demo.aliyuncs.com"
        payload = {"messages": [{"role": "user", "content": host}],
                   "model": "gemini-4-carbon-high", "stream": True}
        alias = masking.Masking(self.server.mask_key).mask(host)
        args = json.dumps({"url": alias})
        frames = []
        for piece in (args[:14], args[14:]):
            call = {"index": 0, "function": {"arguments": piece}}
            event = {"choices": [{"delta": {"tool_calls": [call]}}]}
            frames.append(b"data: " + json.dumps(event).encode() + b"\n\n")
        tool = b"".join(frames)
        with patch.object(retry, "_retry_seconds", return_value=0):
            response = self.post([upstream(200, tool + ACCOUNT_ERROR, "text/event-stream"),
                                  upstream(200, tool + b"data: [DONE]\n\n", "text/event-stream")],
                                 chunked=True, payload=payload)
        self.assertEqual(self.server.opener.open.call_count, 2)
        for attempt in self.server.opener.open.call_args_list:
            request = attempt.args[0]
            self.assertNotIn(host.encode(), request.data)
            self.assertIn(alias.encode(), request.data)
            self.assertEqual(json.loads(request.data)["model"], retry.AGY_CARBON_MODEL)
            self.assertEqual(request.get_header("Authorization"), "Bearer omni-key")
        self.assertIsNone(response.getheader("Content-Length"))
        output = response.read()
        self.assertNotIn(b"event: error", output)
        events = [json.loads(line[5:]) for line in output.splitlines() if line.startswith(b"data: {")]
        self.assertEqual(len(events), 2)
        result = "".join(e["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] for e in events)
        self.assertEqual(json.loads(result), {"url": host})

    def test_vertex_json_with_gzip_input_restores_function_args_and_preserves_auth(self):
        host = "demo.aliyuncs.com"
        payload = {"contents": [{"parts": [{"text": host}]}]}
        alias = masking.Masking(self.server.mask_key).mask(host)
        reply = {"candidates": [{"content": {"parts": [{"functionCall": {"args": {"url": alias}}}]}}]}
        self.server.neon_key = "neon-key"
        response = self.post([upstream(200, reply)], stream=False,
                             path="/v1beta/models/gemini-4-neon:generateContent",
                             raw_body=gzip.compress(json.dumps(payload).encode()),
                             request_headers=b"Content-Encoding: gzip\r\nx-goog-api-key: before\r\n")
        request = self.server.opener.open.call_args.args[0]
        self.assertIn(alias.encode(), request.data)
        self.assertNotIn(host.encode(), request.data)
        self.assertEqual(request.get_header("X-goog-api-key"), "neon-key")
        self.assertIsNone(request.get_header("Content-encoding"))
        self.assertIsNone(response.getheader("Content-Length"))
        part = json.loads(response.read())["candidates"][0]["content"]["parts"][0]
        self.assertEqual(part["functionCall"]["args"]["url"], host)

    def test_masked_stream_without_retry(self):
        self.server.retry_enabled = False
        host = "demo.aliyuncs.com"
        alias = masking.Masking(self.server.mask_key).mask(host)
        payload = {"messages": [{"role": "user", "content": host}], "stream": True}
        reply = ANSWER.replace(b'"hi"', json.dumps(alias).encode())
        response = self.post([upstream(200, reply, "text/event-stream")], payload=payload,
                             request_headers=b"Accept-Encoding: gzip\r\n")
        request = self.server.opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Accept-encoding"), "identity")
        self.assertIn(alias.encode(), request.data)
        self.assertNotIn(host.encode(), request.data)
        self.assertIn(host.encode(), response.read())

    def test_masking_rejects_unreadable_body_locally(self):
        for headers, body, expected in ((b"", b"not JSON", 400), (b"", b"[]", 400),
                                        (b"Content-Encoding: gzip\r\n", b"invalid", 400),
                                        (b"Content-Encoding: br\r\n", b"binary", 415)):
            with self.subTest(headers=headers):
                response = self.post([], request_headers=headers, raw_body=body)
                self.assertEqual(response.status, expected)
                self.server.opener.open.assert_not_called()

    @unittest.skipUnless(magpie.SUPPORTED, "requires the bundled worker")
    def test_real_magpie_retry_reuses_masked_request_for_vertex(self):
        host = "only-local.aliyuncs.com"
        payload = {"contents": [{"role": "user", "parts": [{"text": host}]}]}
        with tempfile.TemporaryDirectory() as home, magpie.Engine(
            {"HOME": home, "AGYMR_GUARD": "0"}
        ) as engine:
            self.server.engine = engine
            self.server.carbon_key = "carbon-test-key"
            self.server.map_carbon = True
            probe = json.loads(json.dumps(payload))
            engine.mask(probe).close()
            alias = probe["contents"][0]["parts"][0]["text"]
            result = {"candidates": [{"content": {"parts": [{"text": alias}]}}]}
            body = b"data: " + json.dumps(result).encode() + b"\n\n"
            with patch.object(retry, "_retry_seconds", return_value=0):
                response = self.post(
                    [upstream(200, body + ACCOUNT_ERROR, "text/event-stream"),
                     upstream(200, body, "text/event-stream")],
                    path="/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse",
                    raw_body=gzip.compress(json.dumps(payload).encode()),
                    request_headers=b"Content-Encoding: gzip\r\n",
                )
            attempts = self.server.opener.open.call_args_list
            self.assertEqual(len(attempts), 2)
            for attempt in attempts:
                req = attempt.args[0]
                self.assertIn(alias.encode(), req.data)
                self.assertNotIn(host.encode(), req.data)
                self.assertIn(b"placeholders", req.data)
                self.assertIn("/models/gemini-4-carbon:", req.full_url)
                self.assertEqual(req.get_header("Authorization"), "Bearer carbon-test-key")
            self.assertEqual(response.read().count(host.encode()), 1)

    @unittest.skipUnless(magpie.SUPPORTED, "requires the bundled worker")
    def test_clipped_vertex_tool_result_is_masked_before_forwarding(self):
        fragment = "sample." + "alibaba-inc" + ".c"
        log = "host: " + fragment + "\r\nnext"
        payload = {"contents": [
            {"role": "user", "parts": [{"functionResponse": {
                "name": "run_command", "response": {"output": log},
            }}]},
            {"role": "user", "parts": [{"text": "<USER_REQUEST>\n继续\n</USER_REQUEST>"}]},
        ]}
        error = {"routify_response": {"success": False, "status": 400,
                                      "error_message": "MTEE_CONTENT_BLOCKED"}}
        wire = b"data: " + json.dumps(error).encode() + b"\n\n"
        with tempfile.TemporaryDirectory() as home, magpie.Engine(
            {"HOME": home, "AGYMR_GUARD": "0"}, offline=True
        ) as engine, patch.object(retry._Handler, "_wait_for_retry", return_value=False) as wait:
            self.server.engine = engine
            reply = self.post(
                [upstream(400, wire, "text/event-stream")],
                path="/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse",
                raw_body=gzip.compress(json.dumps(payload).encode()),
                request_headers=b"Content-Encoding: gzip\r\n",
            )
            self.server.opener.open.assert_called_once()
            sent = json.loads(self.server.opener.open.call_args.args[0].data)
            self.assertNotIn(fragment, json.dumps(sent))
            parts = sent["contents"][0]["parts"]
            masked = parts[0]["functionResponse"]["response"]["output"]
            self.assertEqual(masking._PLACEHOLDER.sub("HOST", masked), "host: HOST\r\nnext")
            self.assertEqual([list(p) for p in parts], [["functionResponse"]])
            self.assertIn("placeholders", sent["systemInstruction"]["parts"][0]["text"])
            wait.assert_not_called()
            self.assertEqual(reply.status, 400)
            self.assertEqual(json.loads(reply.read().split(b"data:", 1)[1]), error)

    @unittest.skipUnless(magpie.SUPPORTED, "requires the bundled worker")
    def test_resumed_vertex_history_drops_blocked_echo_without_other_mask_hits(self):
        # A diagnostic script prints Python dicts containing a JSON error each.
        error = {"routify_response": {"success": False, "status": 400,
                                      "error_message": "MTEE_CONTENT_BLOCKED",
                                      "trace_id": "trace-1", "request_id": "request-1"},
                 "message": "内容安全检测不通过，请检查您的请求；命中内容：Sample"}
        line = "crit_err: " + repr({"message": "http_400: " + json.dumps(error, ensure_ascii=False)})
        log = "\r\n".join([line] * 5 + ["next line"])
        payload = {"contents": [
            {"role": "user", "parts": [{"functionResponse": {
                "name": "run_command", "response": {"output": log},
            }}]},
            {"role": "user", "parts": [{"text": "<USER_REQUEST>\n继续\n</USER_REQUEST>"}]},
        ]}
        with tempfile.TemporaryDirectory() as home, magpie.Engine(
            {"HOME": home, "AGYMR_GUARD": "0"}, offline=True
        ) as engine, patch.object(engine, "mask", wraps=engine.mask) as mask:
            self.server.engine = engine
            reply = self.post(
                [upstream(200, {"candidates": []})],
                path="/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse",
                raw_body=gzip.compress(json.dumps(payload).encode()),
                request_headers=b"Content-Encoding: gzip\r\n",
            )
            self.assertEqual(reply.status, 200)
            self.assertNotIn("Sample", str(mask.call_args.args[0]))
            sent = json.loads(self.server.opener.open.call_args.args[0].data)
            self.assertEqual(sent, json.loads(json.dumps(payload).replace("Sample", "[REDACTED]")))

    def test_openai_history_strips_blocked_echo_before_retry_and_keeps_other_masks(self):
        text = "内容安全检测不通过；命中内容：Sample\nurl=demo.aliyuncs.com"
        payload = {"messages": [{"role": "tool", "content": text},
                                {"role": "user", "content": "继续"}]}
        with patch.object(retry, "_retry_seconds", return_value=0):
            reply = self.post([upstream(429, b"busy"), upstream(200, ANSWER, "text/event-stream")],
                              payload=payload)
        attempts = self.server.opener.open.call_args_list
        self.assertEqual(len(attempts), 2)
        for call in attempts:
            sent = json.loads(call.args[0].data)
            self.assertNotIn("Sample", str(sent))
            self.assertNotIn("demo.aliyuncs.com", str(sent))
            self.assertIn("[REDACTED]", str(sent))
            self.assertIn("{{ALI_ENDPOINT_", str(sent))
        self.assertEqual(reply.read(), ANSWER)

    def test_blocked_detail_alone_obeys_masking_switch_without_retry(self):
        self.server.retry_enabled = False
        text = "内容安全检测不通过；命中内容：Sample"
        payload = {"messages": [{"role": "tool", "content": text}]}
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.server.mask_key = b"test" if enabled else None
                reply = self.post([upstream(200, {"text": "[REDACTED]"})], payload=payload)
                expected = text.replace("Sample", "[REDACTED]") if enabled else text
                sent = json.loads(self.server.opener.open.call_args.args[0].data)
                self.assertEqual(sent, {"messages": [{"role": "tool", "content": expected}]})
                self.assertEqual(json.load(reply), {"text": "[REDACTED]"})

    def test_mtee_error_with_retryable_words_in_echo_remains_terminal(self):
        error = {"routify_response": {"success": False, "status": 400,
                                      "error_message": "MTEE_CONTENT_BLOCKED"},
                 "message": "内容安全检测不通过；命中内容：rate limit exceeded"}
        wire = b"data: " + json.dumps(error).encode() + b"\n\n"
        with patch.object(retry._Handler, "_wait_for_retry", return_value=False) as wait:
            reply = self.post([upstream(400, wire, "text/event-stream")])
            wait.assert_not_called()
            self.assertEqual((reply.status, reply.read()), (400, wire))

    def test_plain_and_nested_content_blocks_never_retry(self):
        message = "内容安全检测不通过；命中内容：rate limit exceeded"
        for wire in (message.encode(), json.dumps({"error": {"message": message}}).encode(),
                     json.dumps({"error": {"message": json.dumps(message)}}).encode(),
                     b'{"code":"MTEE_CONTENT_BLOCKED","error":{"message":"account disabled"}}',
                     b'data: {"code":"MTEE_CONTENT_BLOCKED"}\n\ndata: {"error":{"code":429}}\n\n',
                     b'data: {"error":{"type":"MTEE_CONTENT_BLOCKED","code":429}}\n\n'):
            with self.subTest(wire=wire), patch.object(retry._Handler, "_wait_for_retry", return_value=False) as wait:
                reply = self.post([upstream(400, wire)])
                wait.assert_not_called()
                self.assertEqual((reply.status, reply.read()), (400, wire))

    @unittest.skipUnless(magpie.SUPPORTED, "requires the bundled worker")
    def test_real_magpie_worker_exit_blocks_forwarding(self):
        with tempfile.TemporaryDirectory() as home, magpie.Engine(
            {"HOME": home, "AGYMR_GUARD": "0"}
        ) as engine:
            self.server.engine = engine
            engine.process.terminate()
            engine.process.wait(timeout=5)
            response = self.post([], payload={"messages": [{"role": "user", "content": "x.aliyuncs.com"}]})
            self.assertEqual(response.status, 503)
            self.server.opener.open.assert_not_called()

    def test_resumed_tool_image_omission_survives_gzip_and_retry_without_text_masks(self):
        image = b"tool-image"
        self.server.omitted_images = frozenset([hashlib.sha256(image).hexdigest()])
        self.server.mask_key = None
        data = base64.b64encode(image).decode()
        tool = {"name": "read_file", "response": {"output": "Showing binary file of type image/png"},
                "parts": [{"inlineData": {"mimeType": "image/png", "data": data}}]}
        sibling = {"functionResponse": {"name": "run_command", "response": {"output": "OK"}}}
        payload = {"contents": [
            {"role": "user", "parts": [{"functionResponse": tool}, sibling]},
            {"role": "user", "parts": [{"text": "继续"}]},
        ]}
        with patch.object(retry, "_retry_seconds", return_value=0):
            reply = self.post(
                [upstream(429, b"busy"), upstream(200, {"candidates": []})],
                path="/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse",
                raw_body=gzip.compress(json.dumps(payload).encode()),
                request_headers=b"Content-Encoding: gzip\r\n",
            )
        self.assertEqual(reply.status, 200)
        attempts = self.server.opener.open.call_args_list
        self.assertEqual(len(attempts), 2)
        for attempt in attempts:
            req = attempt.args[0]
            self.assertNotIn(data.encode(), req.data)
            self.assertIsNone(req.get_header("Content-encoding"))
            sent = json.loads(req.data)["contents"]
            first, second = sent[0]["parts"]
            self.assertNotIn("parts", first["functionResponse"])
            self.assertIn("image omitted", first["functionResponse"]["response"]["output"])
            self.assertEqual(second, sibling)
            self.assertEqual(sent[1], payload["contents"][1])

    def test_invalid_image_fails_locally_when_exclusions_are_requested(self):
        self.server.omitted_images = frozenset(["0" * 64])
        blob = {"inlineData": {"mimeType": "image/png", "data": "!invalid!"}}
        reply = self.post([], payload={"contents": [{"parts": [blob]}]})
        self.assertEqual(reply.status, 400)
        self.server.opener.open.assert_not_called()

    def test_masking_opt_out_preserves_body(self):
        env = {"AGY_LLM_GATEWAY_URL": "http://localhost", "AGYMR_REDACT": "0"}
        with retry.RetryGateway(env) as gateway:
            self.assertIsNone(gateway.mask_key)
        self.server.mask_key = None
        payload = {"messages": [{"role": "user", "content": "demo.aliyuncs.com"}]}
        response = self.post([upstream(200, ANSWER, "text/event-stream")], payload=payload)
        self.assertEqual(self.server.opener.open.call_args.args[0].data, self.body)
        self.assertEqual(response.read(), ANSWER)

    def test_openai_preserves_carbon_provider_and_effort(self):
        self.server.map_carbon = True
        for model, expected in (("gemini-4-carbon", "gemini-4-carbon"),
                                ("gemini-4-carbon-high", "gemini-4-carbon"),
                                ("vertex_ai.gemini-4-carbon", "vertex_ai.gemini-4-carbon"),
                                ("vertex_ai.gemini-4-carbon-low", "vertex_ai.gemini-4-carbon"),
                                ("gemini-4-neon", "gemini-4-neon")):
            with self.subTest(model=model):
                payload = {"model": model, "reasoning_effort": "medium", "stream": True}
                response = self.post([upstream(200, ANSWER, "text/event-stream")],
                                     chunked=True, payload=payload)
                request = self.server.opener.open.call_args.args[0]
                self.assertEqual(response.read(), ANSWER)
                expected_body = {**payload, "model": expected}
                if model == "vertex_ai.gemini-4-carbon-low":
                    expected_body["reasoning_effort"] = "low"
                self.assertEqual(json.loads(request.data), expected_body)
                if model == expected:
                    self.assertEqual(request.data, self.body)

    def test_openai_neon_xhigh_only_fills_missing_effort_on_configured_streams(self):
        self.server.map_carbon = True
        self.server.neon_key = "test-neon"
        for enabled, stream, effort, expected in (
            (True, True, None, "xhigh"),
            (True, True, "low", "low"),
            (True, True, "medium", "medium"),
            (True, True, "high", "high"),
            (True, True, "xhigh", "xhigh"),
            (True, False, None, None),
            (False, True, None, None),
        ):
            with self.subTest(enabled=enabled, stream=stream, effort=effort):
                self.server.neon_xhigh = enabled
                payload = {"model": "gemini-4-neon", "stream": stream}
                if effort:
                    payload["reasoning_effort"] = effort
                self.post([upstream(200, {})], payload=payload)
                request = self.server.opener.open.call_args.args[0]
                self.assertEqual(json.loads(request.data).get("reasoning_effort"), expected)
                self.assertEqual(request.get_header("Authorization"), "Bearer test-neon")

    def test_vertex_preserves_carbon_provider_and_body(self):
        self.server.map_carbon = True
        self.server.base_url = "https://gateway.example/protocol/vertex"
        for in_model, out_model in (
            ("gemini-4-carbon", "gemini-4-carbon"),
            ("gemini-4-carbon-low", "gemini-4-carbon"),
            ("vertex_ai.gemini-4-carbon", "vertex_ai.gemini-4-carbon"),
            ("vertex_ai.gemini-4-carbon-high", "vertex_ai.gemini-4-carbon"),
            ("gemini-4-neon", "gemini-4-neon"),
        ):
            with self.subTest(in_model=in_model):
                response = self.post(
                    [upstream(200, ANSWER, "text/event-stream")],
                    path=f"/v1beta/models/{in_model}:streamGenerateContent?alt=sse",
                    payload={"generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}},
                )
                request = self.server.opener.open.call_args.args[0]
                self.assertEqual(response.read(), ANSWER)
                self.assertEqual(
                    request.full_url,
                    f"https://gateway.example/protocol/vertex/v1beta/models/{out_model}:streamGenerateContent?alt=sse",
                )
                if in_model == "vertex_ai.gemini-4-carbon-high":
                    self.assertEqual(json.loads(request.data), {
                        "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}
                    })
                else:
                    self.assertEqual(request.data, self.body)

    def test_vertex_carbon_variants_replace_generic_effort_in_both_protocols(self):
        self.server.map_carbon = True
        for effort in ("low", "medium", "high"):
            for snake in (False, True):
                config = "generation_config" if snake else "generationConfig"
                thinking = "thinking_config" if snake else "thinkingConfig"
                budget = "thinking_budget" if snake else "thinkingBudget"
                level = "thinking_level" if snake else "thinkingLevel"
                include = "include_thoughts" if snake else "includeThoughts"
                payload = {config: {thinking: {budget: 4096, include: True}, "temperature": 0.5}}
                for method in ("generateContent", "streamGenerateContent"):
                    with self.subTest(effort=effort, snake=snake, method=method):
                        response = self.post([upstream(200, {})], payload=payload,
                            path=f"/v1beta/models/vertex_ai.gemini-4-carbon-{effort}:{method}")
                        request = self.server.opener.open.call_args.args[0]
                        self.assertIn(f"vertex_ai.gemini-4-carbon:{method}", request.full_url)
                        self.assertEqual(json.loads(request.data), {
                            config: {thinking: {level: effort.upper(), include: True}, "temperature": 0.5}
                        })
                        self.assertEqual(response.status, 200)
            payload = {"model": f"vertex_ai.gemini-4-carbon-{effort}", "reasoning_effort": "medium"}
            self.post([upstream(200, {})], payload=payload)
            self.assertEqual(json.loads(self.server.opener.open.call_args.args[0].data), {
                "model": "vertex_ai.gemini-4-carbon", "reasoning_effort": effort
            })

    def test_count_tokens_does_not_gain_generation_parameters(self):
        self.server.map_carbon = True
        payload = {"contents": [{"role": "user", "parts": [{"text": "OK"}]}]}
        self.post([upstream(200, {"totalTokens": 1})], payload=payload,
                  path="/v1beta/models/vertex_ai.gemini-4-carbon-low:countTokens")
        request = self.server.opener.open.call_args.args[0]
        self.assertTrue(request.full_url.endswith("vertex_ai.gemini-4-carbon:countTokens"))
        self.assertEqual(json.loads(request.data), payload)

    def test_routes_per_model_api_keys_for_carbon_and_neon(self):
        self.server.map_carbon = True
        self.server.carbon_key = "sk-omni-key"
        self.server.neon_key = "sk-cua-key"

        # 1) Vertex protocol: Carbon gets OMNI key, Neon gets CUA key
        self.server.base_url = "https://gateway.example/protocol/vertex"
        for in_model, out_model, expected_key in (
            ("gemini-4-carbon", "gemini-4-carbon", "sk-omni-key"),
            ("vertex_ai.gemini-4-carbon", "vertex_ai.gemini-4-carbon", "sk-omni-key"),
            ("gemini-4-neon", "gemini-4-neon", "sk-cua-key"),
            ("gemini-pro-orchestrator", "gemini-pro-orchestrator", "test"),
        ):
            with self.subTest(protocol="vertex", in_model=in_model):
                response = self.post(
                    [upstream(200, ANSWER, "text/event-stream")],
                    path=f"/v1beta/models/{in_model}:streamGenerateContent?alt=sse",
                    payload={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                )
                request = self.server.opener.open.call_args.args[0]
                self.assertEqual(response.read(), ANSWER)
                self.assertIn(f"/v1beta/models/{out_model}:", request.full_url)
                self.assertEqual(request.get_header("Authorization"), f"Bearer {expected_key}")

        # 2) OpenAI protocol: Carbon gets OMNI key, Neon gets CUA key
        self.server.base_url = "https://gateway.example/protocol/openai"
        for in_model, out_model, expected_key in (
            ("gemini-4-carbon", "gemini-4-carbon", "sk-omni-key"),
            ("vertex_ai.gemini-4-carbon", "vertex_ai.gemini-4-carbon", "sk-omni-key"),
            ("gemini-4-neon", "gemini-4-neon", "sk-cua-key"),
        ):
            with self.subTest(protocol="openai", in_model=in_model):
                response = self.post(
                    [upstream(200, ANSWER, "text/event-stream")],
                    path="/v1/chat/completions",
                    payload={"model": in_model, "stream": True},
                )
                request = self.server.opener.open.call_args.args[0]
                self.assertEqual(response.read(), ANSWER)
                self.assertEqual(json.loads(request.data)["model"], out_model)
                self.assertEqual(request.get_header("Authorization"), f"Bearer {expected_key}")

    def test_vertex_retry_keeps_http_status_uncommitted_so_terminal_errors_reach_agy(self):
        self.server.map_carbon = True
        self.server.base_url = "https://gateway.example/protocol/vertex"
        err_body = {"error": {"code": 401, "message": "Invalid API key", "status": "UNAUTHENTICATED"}}
        with patch.object(retry, "_retry_seconds", return_value=0):
            response = self.post(
                [upstream(429, b"busy"), upstream(401, err_body)],
                path="/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse",
                payload={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            self.assertEqual(response.status, 401)
            self.assertEqual(json.loads(response.read()), err_body)
        self.assertEqual(self.server.opener.open.call_count, 2)

    def test_mapping_without_retries_delivers_rate_limit_to_agy(self):
        self.server.map_carbon = True
        self.server.retry_enabled = False
        response = self.post([upstream(429, b"busy", extra=b"Retry-After: 45\r\n")],
                             payload={"model": "gemini-4-carbon", "stream": True})
        request = self.server.opener.open.call_args.args[0]
        self.assertEqual((response.status, response.read()), (429, b"busy"))
        self.assertEqual(response.headers["Retry-After"], "45")
        self.assertEqual(self.server.opener.open.call_count, 1)
        self.assertEqual(json.loads(request.data)["model"], "gemini-4-carbon")

    def test_unmodified_relay_preserves_headers_and_exposes_truncated_body(self):
        self.server.retry_enabled = False
        response = self.post([upstream(
            200, b"abc", declared_length=10,
            extra=(b"Server: upstream\r\nDate: Thu, 01 Jan 1970 00:00:00 GMT\r\n"
                   b"Warning: 199 one\r\nWarning: 299 two\r\n"
                   b"Connection: Keep-Alive, X-First\r\nConnection: X-Second\r\n"
                   b"X-First: hidden\r\nX-Second: hidden\r\n"),
        )])
        self.assertEqual((response.status, response.reason), (200, "Test"))
        self.assertEqual(response.headers.get_all("Server"), ["upstream"])
        self.assertEqual(response.headers.get_all("Date"), ["Thu, 01 Jan 1970 00:00:00 GMT"])
        self.assertEqual(response.headers.get_all("Warning"), ["199 one", "299 two"])
        self.assertIsNone(response.getheader("X-First"))
        self.assertIsNone(response.getheader("X-Second"))
        self.assertEqual(response.getheader("Content-Length"), "10")
        with self.assertRaises(http.client.IncompleteRead) as truncated:
            response.read()
        self.assertEqual(truncated.exception.partial, b"abc")

    def test_relay_keeps_requested_content_encoding_when_retries_are_disabled(self):
        for retry_enabled, expected in ((False, "gzip"), (True, "identity")):
            with self.subTest(retry=retry_enabled):
                self.server.retry_enabled = retry_enabled
                response = self.post([upstream(200, ANSWER, "text/event-stream")],
                                     request_headers=b"Accept-Encoding: gzip\r\n")
                request = self.server.opener.open.call_args.args[0]
                self.assertEqual(request.get_header("Accept-encoding"), expected)
                self.assertEqual(response.read(), ANSWER)
                length = str(len(ANSWER)) if not retry_enabled else None
                self.assertEqual(response.getheader("Content-Length"), length)

    def test_loopback_upstream_bypasses_environment_proxy(self):
        for host, bypass in (("localhost", True), ("127.0.0.7", True), ("[::1]", True),
                             ("[::ffff:127.0.0.7]", True), ("gateway.example", False)):
            with self.subTest(host=host), patch.object(retry, "build_opener") as build_opener:
                with retry.RetryGateway({"AGY_LLM_GATEWAY_URL": f"http://{host}"}):
                    handlers = build_opener.call_args.args
                proxies = [handler.proxies for handler in handlers if isinstance(handler, retry.ProxyHandler)]
                self.assertEqual(proxies, [{}] if bypass else [])

    def test_many_failures_then_one_reply_to_hi(self):
        failures = []
        eligible = {"error": {"message": json.dumps({"error": {
            "code": 403, "message": "Access requires an eligible paid billing account"}})}}
        provider_error = {"routify_response": {"success": False,
                                               "error_message": "UPSTREAM_PARAMETER_ILLEGAL"},
                          "suitable_provider_error": {"error": {
                              "message": 'Invalid JSON payload received. Unknown name "max_completion_tokens"'}}}
        for _ in range(4):
            failures.extend([
                upstream(403, b"event: error\ndata: " + json.dumps(eligible).encode() + b"\n\n"),
                upstream(400, b"data: " + json.dumps(ROUTER_FAILOVER).encode() + b"\n"),
                upstream(429, b"busy", extra=b"Retry-After: 45\r\n"),
                upstream(400, provider_error),
                upstream(200, ROLE + ACCOUNT_ERROR, "text/event-stream"),
            ])
        failures.append(upstream(200, ROLE + ANSWER, "text/event-stream"))
        with patch.object(retry, "_retry_seconds", return_value=0) as delays:
            response = self.post(failures, chunked=True)
            output = response.read()
        self.assertEqual(response.status, 200)
        self.assertEqual(output.count(ROLE), 1)
        self.assertEqual(output.count(ANSWER), 1)
        self.assertNotIn(b"event: error", output)
        self.assertEqual([call.args[1] for call in delays.call_args_list], [1] * 20)
        self.assertIn("45", [call.args[0] for call in delays.call_args_list])
        self.assertEqual(self.server.opener.open.call_count, 21)
        for call in self.server.opener.open.call_args_list:
            request = call.args[0]
            self.assertEqual(request.full_url, "https://gateway.example/openai/v1/chat/completions")
            self.assertEqual(request.data, self.body)
            self.assertEqual(request.get_header("Authorization"), "Bearer test")

    def test_explicit_unrelated_error_in_failover_envelope(self):
        body = {**ROUTER_FAILOVER, "suitable_provider_error": {
            "error": {"message": "context length exceeded"}}}
        response = self.post([upstream(400, body)])
        self.assertEqual(response.status, 400)
        self.assertEqual(json.loads(response.read()), body)
        self.assertEqual(self.server.opener.open.call_count, 1)

    def test_vertex_model_turn_400_retries_without_attempt_limit(self):
        body = b"data: " + json.dumps(MODEL_TURN_ERROR).encode() + b"\n\n"
        answer = b'data: {"candidates":[{"content":{"parts":[{"text":"OK"}]}}]}\n\n'
        failures = [upstream(400, body, "text/event-stream") for _ in range(40)]
        failures.append(upstream(400, body, "text/event-stream", extra=b"Retry-After: 45\r\n"))
        with patch.object(retry._Handler, "_wait_for_retry", return_value=True) as wait:
            response = self.post(
                [*failures, upstream(200, answer, "text/event-stream")],
                path="/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse",
                payload={"contents": [{"role": "model", "parts": [{"text": "partial"}]}]},
            )
        self.assertEqual((response.status, response.read()), (200, answer))
        self.assertEqual([c.args[0] for c in wait.call_args_list], [1] * 40 + [45])
        self.assertEqual(self.server.opener.open.call_count, 42)
        for attempt in self.server.opener.open.call_args_list:
            self.assertEqual(attempt.args[0].data, self.body)

    def test_retries_truncated_empty_and_thought_only_streams_before_delivery(self):
        late = b'data: {"choices":[{"delta":{"content":"discard"}}]}\n\n'
        vertex = b'data: {"candidates":[{"content":{"parts":[{"text":"discard"}]}}]}\n\n'
        failures = [
            (late + b'data: {"choices":[', "malformed_stream"),
            (vertex + b'data: {"can', "malformed_stream"),
            (b'data: {"candidates":[1]}\n\n', "malformed_stream"),
            (b'data: [DONE]\n\n', "empty_stream"),
            (ROLE + b'data: [DONE]\n\n', "empty_stream"),
            (b'data: {"choices":[{"delta":{"reasoning_content":"discard"}}]}\n\n', "empty_stream"),
            (b'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"discard"}]}}]}\n\n',
             "empty_stream"),
            (late, "incomplete_stream"),
            (b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"discard"}}]}}]}\n\n',
             "incomplete_stream"),
        ]
        responses = [upstream(200, body, "text/event-stream") for body, _ in failures]
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                retry._Handler, "_wait_for_retry", return_value=True):
            self.server.retry_log = retry.Path(tmp) / "retry.jsonl"
            reply = self.post([*responses, upstream(200, ANSWER, "text/event-stream")])
            self.assertEqual(reply.read(), ANSWER)
            records = [json.loads(line) for line in self.server.retry_log.read_text().splitlines()]
        self.assertEqual([r["reason"] for r in records if r["event"] == "retry"], [f[1] for f in failures])
        self.assertEqual([r["event"] for r in records].count("complete"), 1)
        self.assertEqual(len({r["request"] for r in records}), 1)
        self.assertNotIn("discard", str(records))

    def test_vertex_tool_completion_and_terminal_sse_errors(self):
        tool = b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"test"}}]}}]}\n\n'
        end = b'data: {"candidates":[{"finishReason":"STOP"}]}\n\n'
        valid = tool + end
        self.assertEqual(self.post([upstream(200, valid, "text/event-stream")]).read(), valid)
        quote = ANSWER.replace(b'"hi"', b'"MTEE_CONTENT_BLOCKED"')
        self.assertEqual(self.post([upstream(200, quote, "text/event-stream")]).read(), quote)
        for failure in (b'event: error\ndata: {"error":{"code":429,"message":"MTEE_CONTENT_BLOCKED"}}\n\n',
                        b'data: {"promptFeedback":{"blockReason":"SAFETY"}}\n\n',
                        b'data: {"candidates":[{"finishReason":"SAFETY"}]}\n\n',
                        b'data: {"error":{"code":401,"message":"unauthenticated"}}\n\n'):
            with self.subTest(error=failure), patch.object(retry._Handler, "_wait_for_retry") as wait:
                response = self.post([upstream(200, tool + failure, "text/event-stream")])
                self.assertEqual(response.read(), failure)
                wait.assert_not_called()

    def test_vertex_first_masked_tool_result_stays_separate_across_retries(self):
        host = "sample.aliyuncs.com"
        call = {"functionCall": {"name": "run_command", "args": {}}, "thoughtSignature": "YWJj"}
        result = {"functionResponse": {"name": "run_command", "response": {"output": host}}}
        payload = {"contents": [{"role": "user", "parts": [{"text": "read"}]},
                                {"role": "model", "parts": [call]},
                                {"role": "user", "parts": [result]}]}
        alias = masking.Masking(self.server.mask_key).mask(host)
        answer = {"candidates": [{"content": {"parts": [{"text": alias}]}, "finishReason": "STOP"}]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                retry._Handler, "_wait_for_retry", return_value=True):
            self.server.retry_log = retry.Path(tmp) / "retry.jsonl"
            response = self.post(
                [upstream(400, MODEL_TURN_ERROR),
                 upstream(200, b"data: " + json.dumps(answer).encode() + b"\n\n", "text/event-stream")],
                path="/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse", payload=payload)
            retries = [r for r in map(json.loads, self.server.retry_log.read_text().splitlines())
                       if r["event"] == "retry"]
        attempts = [c.args[0].data for c in self.server.opener.open.call_args_list]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        sent = json.loads(attempts[0])
        self.assertEqual(sent["contents"], json.loads(json.dumps(payload["contents"]).replace(host, alias)))
        self.assertIn("placeholders", sent["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(response.read().count(host.encode()), 1)
        self.assertEqual(len(retries), 1)
        self.assertFalse(retries[0]["mixed_tool_text"])

    def test_vertex_reports_mixed_parts_without_modifying_caller_text(self):
        for key in ("function_response", "functionResponse"):
            with self.subTest(key=key):
                result = {key: {"response": {"output": "sample.aliyuncs.com"}}}
                payload = {"contents": [{"role": "user", "parts": [result, {"text": "original"}]}]}
                self.assertTrue(masking.Masking(b"test").request(payload))
                self.assertTrue(retry._turn_summary(payload)["mixed_tool_text"])
                self.assertEqual(payload["contents"][-1]["parts"][1:], [{"text": "original"}])

    def test_model_turn_progress_is_private_and_keeps_retrying(self):
        private = "private-value"
        payload = {"contents": [
            {"role": "model", "parts": [{"functionCall": {"name": private}}, {"function_call": {}}]},
            {"role": "user", "parts": [{"functionResponse": {}}, {"function_response": {}}]},
        ]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                retry._Handler, "_wait_for_retry", return_value=True):
            self.server.retry_log = retry.Path(tmp) / "retry.jsonl"
            failures = [upstream(400, MODEL_TURN_ERROR) for _ in range(100)]
            response = self.post([*failures, upstream(200, ANSWER, "text/event-stream")],
                                 path="/v1beta/models/gemini:streamGenerateContent?alt=sse",
                                 payload=payload)
            self.assertEqual(response.read(), ANSWER)
            data = self.server.retry_log.read_text()
        self.assertNotIn(private, data)
        records = [json.loads(line) for line in data.splitlines()]
        last = [r for r in records if r["event"] == "retry"][-1]
        self.assertEqual((last["reason"], last["consecutive"], last["wait_s"]), ("model_turn", 100, 1))
        self.assertEqual((last["last_role"], last["tool_calls"], last["tool_results"]), ("user", 2, 2))
        self.assertEqual((records[-1]["event"], records[-1]["attempt"]), ("complete", 101))
        self.assertEqual(retry._turn_summary({"messages": [{"role": private}]})["last_role"], "unknown")
        self.assertEqual(retry._turn_summary({"messages": [
            {"role": "assistant", "tool_calls": [{}, {}]}, {"role": "tool"}, {"role": "tool"}]}),
            dict(last_role="tool", tool_calls=2, tool_results=2))

    def test_vertex_timeouts_retry_without_attempt_limit(self):
        error = {"error": {"message": TIMEOUT_MESSAGE}}
        answer = b'data: {"candidates":[{"content":{"parts":[{"text":"OK"}]}}]}\n\n'
        failures = [TimeoutError("timed out") for _ in range(12)]
        failures.extend([
            URLError(TimeoutError("timed out")),
            upstream(408, b""), upstream(504, b"gateway unavailable"),
            upstream(500, TIMEOUT_MESSAGE.encode(), "text/plain"),
            upstream(200, error),
            upstream(200, b"event: error\ndata: " + json.dumps(error).encode() + b"\n\n",
                     "text/event-stream", extra=b"Retry-After: 45\r\n"),
        ])
        with patch.object(retry._Handler, "_wait_for_retry", return_value=True) as wait:
            response = self.post(
                [*failures, upstream(200, answer, "text/event-stream")],
                path="/v1beta/models/vertex_ai.gemini-4-carbon-high:streamGenerateContent?alt=sse",
                payload={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
        self.assertEqual((response.status, response.read()), (200, answer))
        self.assertEqual([c.args[0] for c in wait.call_args_list], [1] * 17 + [45])
        self.assertEqual(self.server.opener.open.call_count, len(failures) + 1)
        for attempt in self.server.opener.open.call_args_list:
            self.assertEqual(attempt.args[0].data, self.body)

    def test_retry_interval_configuration(self):
        self.assertEqual(retry.retry_interval({}), 1)
        for invalid in ("-1", "0", "nan", "inf", "", "1s"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "AGYMR_RETRY_INTERVAL"):
                retry.retry_interval({"AGYMR_RETRY_INTERVAL": invalid})
        env = {"AGY_LLM_GATEWAY_URL": "http://127.0.0.1:9", "AGYMR_REDACT": "0",
               "AGYMR_RETRY_INTERVAL": "0.25"}
        with retry.RetryGateway(env) as gateway:
            self.server.retry_interval = gateway.retry_interval
        failures = [upstream(400, MODEL_TURN_ERROR) for _ in range(76)]
        failures.insert(10, upstream(429, b"busy", extra=b"Retry-After: 2\r\n"))
        with patch.object(retry._Handler, "_wait_for_retry", return_value=True) as wait:
            response = self.post([*failures, upstream(200, ANSWER, "text/event-stream")])
        self.assertEqual(response.read(), ANSWER)
        self.assertEqual([c.args[0] for c in wait.call_args_list], [.25] * 10 + [2] + [.25] * 66)
        with retry.RetryGateway({**env, "AGYMR_ACCOUNT_RETRY": "0", "AGYMR_RETRY_INTERVAL": "bad"}) as gateway:
            self.assertFalse(gateway.retry_enabled)

    def test_attempt_timeout_configuration(self):
        self.assertEqual(retry.attempt_timeout({}), 900)
        for invalid in ("-1", "0", "nan", "inf", "", "3s"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "AGYMR_ATTEMPT_TIMEOUT"):
                retry.attempt_timeout({"AGYMR_ATTEMPT_TIMEOUT": invalid})
        self.assertEqual(retry.attempt_timeout({"AGYMR_ATTEMPT_TIMEOUT": "1.5"}), 1.5)

    def test_default_deadline_retries_after_900s_and_accepts_long_generation(self):
        env = {"AGY_LLM_GATEWAY_URL": "http://127.0.0.1:9", "AGYMR_REDACT": "0"}
        with retry.RetryGateway(env) as gateway:
            self.server.attempt_timeout = gateway.attempt_timeout
        replies = iter([(901, ANSWER.replace(b"hi", b"late")), (441, ANSWER)])

        def open_upstream(request, timeout):
            duration, body = next(replies)
            clock.monotonic.return_value += duration
            return upstream(200, body, "text/event-stream")

        with patch.object(retry, "time", wraps=time) as clock, \
             patch.object(retry._Handler, "_wait_for_retry", return_value=True) as wait:
            clock.monotonic.return_value = 0
            response = self.post(open_upstream)
        self.assertEqual(response.read(), ANSWER)
        self.assertEqual([c.kwargs["timeout"] for c in self.server.opener.open.call_args_list], [900, 900])
        wait.assert_called_once_with(1)

    def test_blocked_open_cannot_hold_next_attempt_or_publish_a_late_result(self):
        self.server.attempt_timeout = .08
        release = threading.Event()
        finished = threading.Event()
        stale = upstream(200, b'data: {"tool_calls":["discard"]}\n\n', "text/event-stream")
        original_close = stale.close

        def close():
            original_close()
            finished.set()

        stale.close = close

        def open_upstream(request, timeout):
            if self.server.opener.open.call_count == 1:
                release.wait(3)
                return stale
            return upstream(200, ANSWER, "text/event-stream")

        try:
            with patch.object(retry._Handler, "_wait_for_retry", return_value=True) as waits:
                response = self.post(open_upstream)
        finally:
            release.set()
        self.assertTrue(finished.wait(1))
        self.assertEqual(response.read(), ANSWER)
        self.assertNotIn(b"discard", self.client.reply.getvalue())
        self.assertEqual([c.kwargs["timeout"] for c in self.server.opener.open.call_args_list], [.08, .08])
        waits.assert_called_once_with(1)

    def test_retry_log_tracks_backoff_longer_than_an_attempt_without_private_data(self):
        self.server.attempt_timeout = 1
        with tempfile.TemporaryDirectory() as tmp:
            path = retry.retry_log_path({"XDG_STATE_HOME": tmp})
            self.server.retry_log = path
            with patch.object(retry._Handler, "_wait_for_retry", return_value=True) as wait:
                response = self.post([upstream(429, b"secret", extra=b"Retry-After: 3600\r\n"),
                                      upstream(400, MODEL_TURN_ERROR),
                                      upstream(200, ANSWER, "text/event-stream")],
                                     path="/v1/chat/completions?private=secret")
            self.assertEqual(response.read(), ANSWER)
            self.assertEqual([c.args[0] for c in wait.call_args_list], [3600, 1])
            raw = path.read_text()
            self.assertNotIn("secret", raw)
            self.assertNotIn("Bearer", raw)
            self.assertNotIn("session", raw)
            self.assertNotIn(MODEL_TURN_MESSAGE, raw)
            records = [json.loads(line) for line in raw.splitlines()]
            self.assertEqual(len({r["request"] for r in records}), 1)
            self.assertEqual([r["event"] for r in records],
                             ["attempt", "retry", "attempt", "retry", "attempt", "complete"])
            self.assertEqual(records[1]["reason"], "http_429")
            self.assertEqual(records[1]["wait_s"], 3600)
            self.assertEqual(records[1]["wait_source"], "retry_after")
            self.assertEqual(records[3]["wait_source"], "interval")
            self.assertEqual(records[3]["reason"], "model_turn")
            self.assertEqual(records[-1]["attempt"], 3)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_transient_transport_errors_and_empty_streams_are_retried(self):
        failures = [URLError(ConnectionRefusedError()), http.client.RemoteDisconnected(),
                    ConnectionResetError(), http.client.IncompleteRead(b"part"), upstream(502, b"bad"),
                    upstream(500, b"internal"), upstream(503, b"unavailable"),
                    upstream(200, b": keepalive\n\n", "text/event-stream"),
                    upstream(200, ROLE, "text/event-stream", declared_length=len(ROLE) + 10)]
        with patch.object(retry._Handler, "_wait_for_retry", return_value=True):
            response = self.post([*failures, upstream(200, ANSWER, "text/event-stream")])
        self.assertEqual(response.read(), ANSWER)
        self.assertEqual(self.server.opener.open.call_count, len(failures) + 1)

    def test_bad_log_path_cannot_interrupt_retries_or_override_a_content_block(self):
        self.assertIsNone(retry.retry_log_path({"AGYMR_RETRY_LOG": "0"}))
        with tempfile.TemporaryDirectory() as tmp:
            self.server.retry_log = retry.retry_log_path({"AGYMR_RETRY_LOG": tmp})
            blocked = {"error": {"message": "MTEE_CONTENT_BLOCKED", "code": 429}}
            with patch.object(retry._Handler, "_wait_for_retry", return_value=True) as wait:
                response = self.post([upstream(500, b"busy"), upstream(503, blocked)])
            wait.assert_called_once_with(1)
            self.assertEqual(response.status, 503)
            self.assertEqual(json.load(response), blocked)

    def test_done_finishes_without_reading_until_eof(self):
        response = upstream(200, ANSWER, "text/event-stream")
        response.readline = Mock(side_effect=ANSWER.splitlines(keepends=True))
        self.assertEqual(self.post([response]).read(), ANSWER)

    def test_heartbeat_covers_blocked_headers_stream_read_and_backoff(self):
        beat = threading.Event()
        send = Client.sendall

        def capture(client, data):
            send(client, data)
            if data.startswith(b": agymr"):
                beat.set()

        def wait_for_beat(*args):
            beat.clear()
            self.assertTrue(beat.wait(2), "stream went silent")
            return True

        partial = upstream(200, b"", "text/event-stream")
        tool = b'data: {"tool_calls":[{"id":"discard"}]}\n'

        def stalled_read():
            yield tool
            wait_for_beat()
            raise TimeoutError("read timed out")

        partial.readline = Mock(side_effect=stalled_read())
        calls = iter([partial, upstream(200, ANSWER, "text/event-stream")])

        def attempt(request, timeout):
            wait_for_beat()
            return next(calls)

        with (patch.object(retry, "_HEARTBEAT_INTERVAL", .01),
              patch.object(Client, "sendall", capture),
              patch.object(retry._Handler, "_wait_for_retry", wait_for_beat)):
            response = self.post(attempt, path="/v1beta/models/gemini:streamGenerateContent?alt=sse",
                                 payload={"contents": []})
        self.assertEqual(response.headers.get_content_type(), "text/event-stream")
        output = response.read()
        self.assertGreaterEqual(output.count(b": agymr waiting\n\n"), 4)
        self.assertEqual(output.replace(b": agymr waiting\n\n", b""), ANSWER)
        self.assertEqual(self.server.opener.open.call_count, 2)

    def test_timeout_retries_respect_opt_out_and_quoted_success(self):
        success = {"choices": [{"message": {"content": TIMEOUT_MESSAGE}}]}
        self.assertEqual(json.load(self.post([upstream(200, success)], stream=False)), success)
        self.server.retry_enabled = False
        response = self.post([upstream(504, b"timeout")])
        self.assertEqual((response.status, response.read()), (504, b"timeout"))
        self.assertEqual(self.server.opener.open.call_args.kwargs["timeout"], 300)
        response = self.post([URLError(TimeoutError())])
        self.assertEqual(response.status, 502)
        self.assertEqual(self.server.opener.open.call_count, 3)

    def test_disconnect_during_blocked_open_stops_timeout_replay(self):
        closed = threading.Event()

        def disconnect(client, data):
            if data.startswith(b": agymr"):
                closed.set()
                raise BrokenPipeError
            client.reply.write(data)

        def attempt(request, timeout):
            self.assertTrue(closed.wait(2))
            raise TimeoutError

        with (patch.object(retry, "_HEARTBEAT_INTERVAL", .01),
              patch.object(Client, "sendall", disconnect),
              patch.object(retry._Handler, "_wait_for_retry", return_value=False)):
            self.post(attempt)
        self.assertEqual(self.server.opener.open.call_count, 1)

    def test_model_turn_error_formats_retry_but_quoted_success_does_not(self):
        raw = json.dumps(MODEL_TURN_ERROR).encode()
        nested = {**MODEL_TURN_ERROR["routify_response"],
                  "suitable_provider_error": MODEL_TURN_ERROR["suitable_provider_error"]}
        for body in (raw, b"data:\r\n" + raw, b"data: " + raw[:-8],
                     json.dumps({"routify_response": nested}).encode(),
                     b'{"error":{"message":"Requests ENDING with a model turn are not supported"}}',
                     MODEL_TURN_MESSAGE.encode()):
            with self.subTest(body=body):
                self.assertTrue(retry._retryable_body(body, http_error=True))
        for success in ({"choices": [{"message": {"content": MODEL_TURN_MESSAGE}}]},
                        {"candidates": [{"content": {"parts": [{"text": MODEL_TURN_MESSAGE}]}}]},
                        {"message": MODEL_TURN_MESSAGE}):
            self.assertFalse(retry._retryable_data(json.dumps(success).encode()))

    def test_streamed_model_turn_error_discards_partial_tool_call(self):
        tool = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}\n\n'
        error = b"data: " + json.dumps(MODEL_TURN_ERROR).encode() + b"\n\n"
        with patch.object(retry, "_retry_seconds", return_value=0):
            response = self.post([upstream(200, tool + error, "text/event-stream"),
                                  upstream(200, tool + ANSWER, "text/event-stream")])
        output = response.read()
        self.assertEqual(output.count(tool), 1)
        self.assertEqual(output.count(ANSWER), 1)
        self.assertNotIn(MODEL_TURN_MESSAGE.encode(), output)
        self.assertEqual(self.server.opener.open.call_count, 2)

    def test_model_turn_retries_can_be_disabled(self):
        self.server.retry_enabled = False
        body = b"data: " + json.dumps(MODEL_TURN_ERROR).encode() + b"\n\n"
        response = self.post([upstream(400, body, "text/event-stream")])
        self.assertEqual((response.status, response.read()), (400, body))
        self.server.opener.open.assert_called_once()

    def test_unrelated_parameter_error_passes_through(self):
        body = json.dumps({"routify_response": {"success": False,
                                                "error_message": "UPSTREAM_PARAMETER_ILLEGAL"},
                           "suitable_provider_error": {"error": {
                               "message": 'Invalid JSON payload. Unknown name "messages_typo"'}}}).encode()
        response = self.post([upstream(400, body)])
        self.assertEqual((response.status, response.read()), (400, body))
        self.assertEqual(self.server.opener.open.call_count, 1)

    def test_account_error_after_tool_call_retries_without_duplicate_output(self):
        tool = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}\n\n'
        with patch.object(retry, "_retry_seconds", return_value=0):
            response = self.post([upstream(200, tool + ACCOUNT_ERROR, "text/event-stream"),
                                  upstream(200, tool + ANSWER, "text/event-stream")])
            output = response.read()
        self.assertEqual(output.count(tool), 1)
        self.assertEqual(output.count(ANSWER), 1)
        self.assertNotIn(b"event: error", output)
        self.assertEqual(self.server.opener.open.call_count, 2)

    def test_retains_nonstreaming_reply(self):
        success = b'{"choices":[{"message":{"content":"unsupported account type"}}]}'
        with patch.object(retry, "_retry_seconds", return_value=0):
            response = self.post([upstream(200, {"error": {"message": "账号类型不支持"}}),
                                  upstream(200, success)], stream=False)
            self.assertEqual(response.read(), success)
            self.assertEqual(response.headers.get_content_type(), "application/json")
        self.assertEqual(self.server.opener.open.call_count, 2)

    def test_cancel_during_retry_after(self):
        reader, writer = os.pipe()
        os.close(writer)  # EOF is immediately readable during backoff.
        with os.fdopen(reader, "rb") as closed_client:
            handler = retry._Handler.__new__(retry._Handler)
            handler.server = self.server
            handler.connection = closed_client
            handler.stream = False
            handler.disconnected = threading.Event()
            self.assertFalse(handler._wait_for_retry(180))

    def test_nonaccount_error_after_wait_is_delivered(self):
        with patch.object(retry, "_retry_seconds", return_value=0):
            response = self.post([upstream(429, b"busy"),
                                  upstream(401, {"error": {"message": "invalid API key"}})])
            self.assertIn(b"invalid API key", response.read())
        self.assertEqual(self.server.opener.open.call_count, 2)

    def test_transport_failure_after_wait_is_reported(self):
        with patch.object(retry, "_retry_seconds", return_value=0):
            response = self.post([upstream(429, b"busy"), OSError("disconnected")])
            self.assertIn(b"Could not complete the upstream gateway request", response.read())
        self.assertEqual(self.server.opener.open.call_count, 2)

    def test_retry_after(self):
        self.assertEqual(retry._retry_seconds("90", 30), 90)
        self.assertEqual(retry._retry_seconds("invalid", 2), 2)
        with patch("time.time", return_value=60):
            self.assertEqual(retry._retry_seconds("Thu, 01 Jan 1970 00:03:00 GMT", 1), 120)

    def test_cli_routes_same_arguments_and_upstream_environment(self):
        with patch.dict(os.environ, {"MODELROUTER_API_KEY_OMNI": "test"}, clear=True), \
             patch.object(cli, "resolve_agy_binary", return_value="/native/agy"), \
             patch.object(cli, "launch_with_retry", return_value=7) as launch, \
             self.assertRaises(SystemExit) as exited:
            cli.main(["--conversation", "thread", "-p", "hi"])
        self.assertEqual(exited.exception.code, 7)
        command, env = launch.call_args.args
        self.assertEqual(command, ["/native/agy", "--conversation", "thread", "-p", "hi"])
        self.assertEqual(env["AGY_LLM_GATEWAY_URL"], cli.DEFAULT_VERTEX_BASE_URL)


class TestAttemptDeadline(unittest.TestCase):
    """Use real sockets so urllib buffering, cancellation and EOF are exercised."""

    def serve(self, server):
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.streaming = threading.Event()
        self.closed = threading.Event()
        streaming, closed = self.streaming, self.closed

        seen = set()

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path in seen or "success" in self.path:
                    self.connection.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\n" + ANSWER)
                    return
                seen.add(self.path)
                prefix = b"HTTP/1.0 200 OK\r\n"
                if "headers" in self.path:
                    prefix += b"X-Unfinished: "
                else:
                    prefix += b'Content-Type: text/event-stream\r\n\r\ndata: {"tool_calls":["discard"]}\n\n: '
                self.connection.sendall(prefix)
                streaming.set()
                # Each recv makes progress. A per-read timeout alone cannot end this request.
                until = time.monotonic() + 4
                try:
                    while time.monotonic() < until:
                        time.sleep(.01)
                        self.connection.sendall(b".")
                except OSError:
                    closed.set()

        upstream = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
        self.gateway = self.serve(retry.RetryGateway({
            "AGY_LLM_GATEWAY_URL": f"http://127.0.0.1:{upstream.server_port}",
            "AGYMR_ATTEMPT_TIMEOUT": "0.25", "AGYMR_REDACT": "0", "XDG_STATE_HOME": tmp.name,
        }))
        self.addCleanup(self.gateway.stopped.set)

    def connect(self, path):
        client = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=3)
        self.addCleanup(client.close)
        client.request("POST", f"/{self.gateway.token}/{path}", b'{"stream":true}')
        return client

    @patch.object(retry, "_HEARTBEAT_INTERVAL", .03)
    @patch.object(retry, "_PROGRESS_INTERVAL", .1)
    @patch.object(retry, "_retry_seconds", return_value=.16)
    def test_trickling_headers_and_unfinished_vertex_event_are_retried_on_same_stream(self, _delay):
        for path in ("headers", "v1beta/models/test:streamGenerateContent?alt=sse"):
            with self.subTest(path=path):
                self.closed.clear()
                with self.connect(path).getresponse() as response:
                    self.assertEqual(response.status, 200)
                    data = response.read()
                    self.assertIn(b": agymr waiting", data)
                    self.assertEqual(data.replace(b": agymr waiting\n\n", b""), ANSWER)
                records = [json.loads(line) for line in self.gateway.retry_log.read_text().splitlines()]
                retry_event = [r for r in records if r["event"] == "retry"][-1]
                self.assertEqual(retry_event["phase"], "headers" if path == "headers" else "sse")
                self.assertEqual(retry_event["reason"], "attempt_timeout")
                self.assertTrue(any(r["event"] == "waiting" and "idle_s" in r for r in records))
                self.assertGreaterEqual(records[-1]["backoff_s"], .15)
                self.assertTrue(any(r["event"] == "backoff" and r["remaining_s"] > 0 for r in records))
                self.assertTrue(self.closed.wait(1), "upstream connection leaked")
                with self.connect("success").getresponse() as response:
                    self.assertEqual(response.read(), ANSWER)

    def test_client_cancellation_interrupts_an_active_read(self):
        self.gateway.attempt_timeout = 120
        with patch.object(retry, "_HEARTBEAT_INTERVAL", .02):
            client = self.connect("v1/chat/completions")
            self.assertTrue(self.streaming.wait(1))
            client.close()
            self.assertTrue(self.closed.wait(1), "cancelled request still reading upstream")


if __name__ == "__main__":
    unittest.main()
