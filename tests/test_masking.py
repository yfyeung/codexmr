"""Local masking rules, JSON fields and streaming boundaries."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from agymr import cli, masking, wordlist


HOST = "demo.aliyuncs.com"


def sse(events):
    return io.BytesIO(b"".join(b"data: " + json.dumps(obj).encode() + b"\n\n" for obj in events))


def read_events(data):
    return [json.loads(line[5:]) for line in data.splitlines() if line.startswith(b"data: {")]


class TestImageExclusions(unittest.TestCase):
    raw = b"example-image"
    data = base64.b64encode(raw).decode()
    digest = hashlib.sha256(raw).hexdigest()
    excluded = frozenset([digest])

    def test_explicit_full_digests_only(self):
        self.assertFalse(masking.image_exclusions({}))
        for value in [self.digest[:12], "g" * 64, self.digest + ",", "  "]:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "AGYMR_OMIT_IMAGE_SHA256"):
                masking.image_exclusions({"AGYMR_OMIT_IMAGE_SHA256": value})
        other = "0" * 64
        env = {"AGYMR_OMIT_IMAGE_SHA256": self.digest.upper() + ", " + other}
        self.assertEqual(masking.image_exclusions(env), {self.digest, other})

    def test_vertex_only_matching_images_removed_from_mixed_result(self):
        target = {"inline_data": {"mime_type": "image/png", "data": self.data}}
        other = {"inlineData": {"mimeType": "image/png", "data": "b3RoZXI="}}
        audio = {"inlineData": {"mimeType": "audio/wav", "data": self.data}}
        tool = {"name": "read_file", "id": "call1", "response": {"output": "log", "ok": True},
                "parts": [target, other, audio]}
        parts = [{"function_response": tool}, {"inlineData": {"mimeType": "image/png", "data": self.data}},
                 {"text": "next", "thoughtSignature": self.data}]
        payload = {"contents": [{"role": "user", "parts": parts}]}
        before = json.dumps(payload)
        self.assertFalse(masking.omit_images(payload, frozenset()))
        self.assertEqual(json.dumps(payload), before)
        self.assertTrue(masking.omit_images(payload, self.excluded))
        self.assertEqual(tool["parts"], [other, audio])
        self.assertEqual(tool["id"], "call1")
        self.assertTrue(tool["response"]["ok"])
        self.assertTrue(tool["response"]["output"].startswith("log\n[image omitted"))
        self.assertIn("image omitted", parts[1]["text"])
        self.assertEqual(parts[2], {"text": "next", "thoughtSignature": self.data})
        self.assertFalse(masking.omit_images(payload, self.excluded))

    def test_openai_ignores_text_and_remote_urls(self):
        prefix = "data:image/png;base64,"
        parts = [
            {"type": "image_url", "image_url": {"url": prefix + self.data, "detail": "high"}},
            {"type": "image_url", "image_url": prefix + "b3RoZXI="},
            {"type": "image_url", "image_url": {"url": "https://example.org/img.png"}},
            {"type": "text", "text": prefix + self.data},
        ]
        before = json.dumps(parts[1:])
        self.assertTrue(masking.omit_images({"messages": [{"content": parts}]}, self.excluded))
        self.assertEqual(parts[0]["type"], "text")
        self.assertNotIn(self.data, str(parts[0]))
        self.assertEqual(json.dumps(parts[1:]), before)


class TestBlockedDetails(unittest.TestCase):
    def test_embedded_json_preserves_structure_ids_and_surrounding_logs(self):
        for ascii_only in (False, True):
            for depth in (1, 2, 3):
                with self.subTest(ascii_only=ascii_only, depth=depth):
                    def log(detail):
                        value = {"message": "内容安全检测不通过；命中内容：" + detail,
                                 "trace_id": "first", "request_id": "second"}
                        for _ in range(depth):
                            value = json.dumps(value, ensure_ascii=ascii_only)
                        return "http_400: " + value + "\r\nOK"

                    text = log('one "two" 三\nfour\\')
                    payload = {"messages": [{"role": "tool", "content": text}]}
                    self.assertTrue(masking.redact_blocked_details(payload))
                    self.assertEqual(payload["messages"][0]["content"], log("[REDACTED]"))
                    self.assertFalse(masking.redact_blocked_details(payload))

    def test_plain_and_clipped_logs_and_structured_responses(self):
        logs = [
            "MTEE_CONTENT_BLOCKED 命中内容: Sample A\r\nnext",
            'data: {"message": "内容安全检测不通过；命中内容：Sample B...',
            {"message": "内容安全检测不通过；命中内容：Sample C\nmore detail", "status": 400},
        ]
        payload = {"contents": [{"parts": [{"function_response": {"response": logs}}]}]}
        self.assertTrue(masking.redact_blocked_details(payload))
        self.assertEqual(logs, [
            "MTEE_CONTENT_BLOCKED 命中内容: [REDACTED]\r\nnext",
            'data: {"message": "内容安全检测不通过；命中内容：[REDACTED]',
            {"message": "内容安全检测不通过；命中内容：[REDACTED]", "status": 400},
        ])

    def test_does_not_touch_unrelated_matches_or_opaque_fields(self):
        error = "内容安全检测不通过；命中内容：Sample"
        payload = {"model": error, "contents": [{"parts": [
            {"text": "MTEE_CONTENT_BLOCKED\n搜索命中内容：Sample"},
            {"text": "内容安全检测不通过，请检查您的请求..."},
            {"text": "命中内容：Sample"},
            {"inlineData": {"data": error}}, {"thoughtSignature": error},
            {"url": "data:image/png;base64," + error}, {"encrypted_content": error},
        ]}]}
        before = json.dumps(payload)
        self.assertFalse(masking.redact_blocked_details(payload))
        self.assertEqual(json.dumps(payload), before)


class TestMasking(unittest.TestCase):
    def setUp(self):
        self.mask = masking.Masking(b"test")

    def test_codexmr_rules_and_exceptions(self):
        for kind, value in (
            ("ALI_ENDPOINT", HOST), ("ALI_ENDPOINT", "demo." + "aliyun-inc.net"),
            ("ALI_DOMAIN", "demo." + "taobao.com"), ("ALI_DOMAIN", "@" + "alipay.com"),
            ("ALI_MODEL_PHRASE", "你是千问（Qwen）大模型"),
            ("ALI_PACKAGE", "com." + "taobao.hsf"), ("ALI_DOC_DOMAIN", "amf.thedevlabel.site"),
        ):
            with self.subTest(kind=kind):
                alias = self.mask.mask(value)
                self.assertNotEqual(alias, value)
                self.assertRegex(alias, r"^\{\{" + kind + r"_[a-z0-9]+\}\}$")
                self.assertEqual(self.mask.restore(alias), value)
        exceptions = "阿里云 支付宝 千问 Qwen alibaba https://U.ALIYUNCS.COM/ {{UNKNOWN_abcd}}"
        self.assertEqual(self.mask.mask(exceptions), exceptions)
        self.assertEqual(self.mask.restore(exceptions), exceptions)

    def test_credential_context_and_overlapping_matches(self):
        key = "sk-" + "aB1x" * 10
        for value in (key, "ghp_" + "b" * 36, "pypi-" + "C" * 90,
                      "Bearer " + key, "password=" + "abc12345",
                      "https://alice:" + key + "@" + HOST + "/abc",
                      "password=-----BEGIN PRIVATE KEY-----\nexample\n-----END PRIVATE KEY-----"):
            masked = self.mask.mask(value)
            self.assertNotEqual(masked, value)
            self.assertNotIn(key, masked)
            self.assertNotIn("example", masked)
            self.assertEqual(self.mask.restore(masked), value)
            self.assertEqual(self.mask.mask(masked), masked)

    def test_same_session_aliases_per_request_reverse_maps(self):
        other = masking.Masking(b"test")
        alias = self.mask.mask(HOST)
        self.assertEqual(other.restore(alias), alias)
        self.assertEqual(other.mask(HOST), alias)
        self.assertNotEqual(masking.Masking(b"new").mask(HOST), alias)
        self.assertEqual(self.mask.mask(f"{HOST} {HOST}"), f"{alias} {alias}")

    def test_vertex_preserves_binary_signatures_and_masks_nested_tool_data(self):
        payload = {
            "systemInstruction": {"parts": [{"text": HOST}]},
            "contents": [{"parts": [
                {"inlineData": {"mimeType": "image/png", "data": HOST}},
                {"functionCall": {"name": "fetch", "args": {"url": HOST}}, "thoughtSignature": HOST},
                {"functionResponse": {"name": "fetch", "response": {"output": [HOST]}}},
            ]}],
            "tools": [{"functionDeclarations": [{"name": "fetch", "description": HOST}]}],
        }
        self.assertTrue(self.mask.request(payload))
        parts = payload["contents"][0]["parts"]
        system = payload["systemInstruction"]["parts"]
        alias = self.mask.mask(HOST)
        self.assertEqual(system[0]["text"], alias)
        self.assertIn("placeholders", system[1]["text"])
        self.assertEqual(parts[0]["inlineData"]["data"], HOST)
        self.assertEqual(parts[1]["thoughtSignature"], HOST)
        self.assertEqual(parts[1]["functionCall"]["args"]["url"], alias)
        self.assertEqual(parts[2]["functionResponse"]["response"]["output"], [alias])
        self.assertEqual(payload["tools"][0]["functionDeclarations"][0]["description"], alias)

    def test_openai_nested_arguments_and_content_parts(self):
        args = json.dumps({"url": HOST})
        image = "data:image/png;base64," + HOST
        messages = [
            {"role": "system", "content": "Read carefully."},
            {"role": "user", "content": [{"type": "text", "text": HOST},
                                         {"type": "image_url", "image_url": {"url": image}}]},
            {"role": "assistant", "tool_calls": [{"id": "call-1", "function": {"arguments": args}}]},
            {"role": "tool", "tool_call_id": "call-1", "content": HOST},
        ]
        self.assertTrue(self.mask.request({"messages": messages}))
        self.assertEqual(len(messages), 4)
        self.assertTrue(messages[0]["content"].startswith("Read carefully."))
        alias = self.mask.mask(HOST)
        self.assertEqual(messages[1]["content"][0]["text"], alias)
        self.assertEqual(messages[1]["content"][1]["image_url"]["url"], image)
        self.assertEqual(messages[3]["content"], alias)
        masked = messages[2]["tool_calls"][0]["function"]["arguments"]
        self.assertEqual(json.loads(masked)["url"], alias)
        reply = self.mask.response(json.dumps({"choices": [{"message": messages[2]}]}).encode())
        call = json.loads(reply)["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(json.loads(call["function"]["arguments"]), {"url": HOST})
        self.assertEqual(call["id"], "call-1")

    def test_no_match_does_not_add_hint(self):
        payload = {"messages": [{"role": "user", "content": "Qwen"}]}
        before = json.dumps(payload)
        self.assertFalse(self.mask.request(payload))
        self.assertEqual(before, json.dumps(payload))

    def test_sensitive_fields_in_structured_tool_results(self):
        value = "just-a-sample" + "1234"
        result = {"api_key": value, "password": value, "label": "public data"}
        payload = {"contents": [{"parts": [{"functionResponse": {"response": result}}]}]}
        self.assertTrue(self.mask.request(payload))
        self.assertNotIn(value, json.dumps(payload))
        self.assertEqual(result["api_key"], result["password"])
        self.assertEqual(self.mask.restore(result["api_key"]), value)
        self.assertEqual(result["label"], "public data")

    def test_multiline_value_in_json_arguments_survives_stream_and_nonstream(self):
        value = "-----BEGIN " + "PRIVATE KEY-----\nexample\n-----END " + "PRIVATE KEY-----"
        call = {"function": {"name": "save", "arguments": json.dumps({"value": value})}}
        self.mask.request({"messages": [{"role": "assistant", "tool_calls": [call]}]})
        args = call["function"]["arguments"]
        self.assertNotIn("example", args)
        reply = json.loads(self.mask.response(json.dumps(call).encode()))
        self.assertEqual(json.loads(reply["function"]["arguments"])["value"], value)
        events = [{"choices": [{"delta": {"tool_calls": [{"function": {"arguments": piece}}]}}]}
                  for piece in (args[:18], args[18:])]
        restored = read_events(b"".join(self.mask.stream(sse(events))))
        args = "".join(e["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] for e in restored)
        self.assertEqual(json.loads(args)["value"], value)

    def test_count_tokens_does_not_add_system_instruction(self):
        payload = {"contents": [{"parts": [{"text": HOST}]}]}
        self.assertTrue(self.mask.request(payload, count_tokens=True))
        self.assertNotIn(HOST, json.dumps(payload))
        self.assertNotIn("systemInstruction", payload)

    def test_vertex_stream_at_every_boundary(self):
        alias = self.mask.mask(HOST)
        for i in range(1, len(alias)):
            with self.subTest(i=i):
                frames = [{"candidates": [{"content": {"parts": [{"text": text}]}}]}
                          for text in ("hello " + alias[:i], alias[i:] + "!")]
                events = read_events(b"".join(self.mask.stream(sse(frames))))
                texts = [e["candidates"][0]["content"]["parts"][0]["text"] for e in events]
                self.assertEqual("".join(texts), "hello " + HOST + "!")

    def test_stream_parallel_tool_arguments_and_unfinished_text(self):
        tokens = [self.mask.mask(HOST), self.mask.mask("com.taobao.hsf")]
        frames = []
        for i in range(max(map(len, tokens))):
            calls = [{"index": j, "function": {"arguments": token[i]}}
                     for j, token in enumerate(tokens) if i < len(token)]
            frames.append({"choices": [{"delta": {"tool_calls": calls}}]})
        frames.append({"choices": [{"delta": {"content": "literal {{ALI_"}}]})
        data = sse(frames).read() + b"data: [DONE]\n\n"
        output = b"".join(self.mask.stream(io.BytesIO(data)))
        values = ["", ""]
        for e in read_events(output):
            for call in e["choices"][0]["delta"].get("tool_calls", []):
                values[call["index"]] += call["function"]["arguments"]
        self.assertEqual(values, [HOST, "com.taobao.hsf"])
        self.assertIn(b"literal {{ALI_", output)
        self.assertTrue(output.endswith(b"data: [DONE]\n\n"))

    def test_offline_check_no_binary_no_network(self):
        with patch.dict(os.environ, {}, clear=True), patch("agymr.cli.resolve_agy_binary") as binary, \
             patch("agymr.cli.urllib.request.urlopen") as urlopen, \
             patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
            cli.main(["--agymr-check-filter"])
        self.assertEqual(exited.exception.code, 0)
        self.assertIn("passed", out.getvalue())
        self.assertIn("clipped hosts", out.getvalue())
        self.assertIn("blocked log excerpts", out.getvalue())
        binary.assert_not_called()
        urlopen.assert_not_called()

    def test_all_words_check_includes_suffix_prefixes_only_for_hosts(self):
        base = "probe." + "alibaba-inc"
        words = {"active": [base + ".com", "com." + "taobao.hsf"], "removed": ["Qwen"]}
        with patch("importlib.metadata.distribution") as dist, \
                patch.object(cli.magpie, "SUPPORTED", True), \
                patch.object(cli.magpie, "check", return_value=True) as check, \
                patch("sys.stdout", new_callable=io.StringIO):
            dist.return_value.locate_file.return_value.read_text.return_value = json.dumps(words)
            self.assertEqual(cli.check_filter(all_words=True), 0)
        probes, removed = check.call_args.args
        self.assertIn(base + ".c", probes)
        self.assertIn(base + ".co", probes)
        self.assertNotIn("com." + "taobao.hs", probes)
        self.assertEqual(removed, words["removed"])

    def test_offline_registration_export_readded_term_and_removed_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "words.xlsx"
            with ZipFile(path, "w") as book:
                book.writestr("xl/sharedStrings.xml", """<sst xmlns="urn:x">
                    <si><t>已入库</t></si><si><t>已移除</t></si><si><t>Qoder</t></si>
                    <si><t>Qwen</t></si></sst>""")
                book.writestr("xl/worksheets/sheet1.xml", """<worksheet xmlns="urn:x"><sheetData>
                    <row><c r="C2" t="s"><v>2</v></c><c r="D2" t="s"><v>1</v></c></row>
                    <row><c r="C3" t="s"><v>3</v></c><c r="D3" t="s"><v>1</v></c></row>
                    <row><c r="C4" t="inlineStr"><is><t>qoder</t></is></c>
                         <c r="D4" t="s"><v>0</v></c></row>
                    <row><c r="G5" t="s"><v>2</v></c></row>
                    </sheetData></worksheet>""")
            self.assertEqual(wordlist.load(path), (["qoder"], ["Qwen"]))
            with patch("importlib.metadata.distribution") as dist, patch.object(cli.magpie, "SUPPORTED", False), \
                    patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
                cli.main(["--agymr-check-filter", "--all-words", str(path)])
            self.assertEqual(exited.exception.code, 0)
            self.assertIn("1 matches, 1 exceptions", out.getvalue())
            self.assertNotIn("qoder", out.getvalue())
            dist.assert_not_called()
            path.write_bytes(b"not a workbook")
            with self.assertRaisesRegex(cli.AgymrError, "A814401"):
                cli.check_filter(all_words=True, workbook=path)


if __name__ == "__main__":
    unittest.main()
