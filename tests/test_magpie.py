"""Exercise the shipped worker over real pipes, without an upstream or a network."""

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.parse import quote

from agymr import magpie, masking, rules


def user(text):
    return {"messages": [{"role": "user", "content": text}]}


def events(data):
    return [json.loads(line[5:]) for line in data.splitlines() if line.startswith(b"data: {")]


def frame(body):
    return b"data: " + json.dumps(body).encode() + b"\n\n"


class SmallReads(io.BytesIO):
    def read1(self, size):
        return super().read1(7)


@unittest.skipUnless(magpie.SUPPORTED, "bundled Magpie worker requires Linux x86-64")
class TestMagpie(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = dict(HOME=tmp.name, AGYMR_GUARD="0")
        self.engine = magpie.Engine(self.env, offline=True)
        self.addCleanup(self.engine.close)

    def mask(self, text):
        body = user(text)
        response = self.engine.mask(body)
        self.assertIsNotNone(response)
        self.addCleanup(response.close)
        return body["messages"][0]["content"], response

    def test_magpie_known_values_cross_turns_and_lenient_restore(self):
        value = "ExampleTest7777"
        first, _ = self.mask("password=" + value)
        alias, reply = self.mask(value)
        self.assertEqual(first, "password=" + alias)
        self.assertRegex(alias, r"^\{\{SECRET_[a-z2-7]{8}\}\}$")
        # A model can change the case, drop braces or URL-encode a placeholder.
        text = alias.strip("{}").lower() + " " + quote(alias) + " {{SECRET_unknown1}}"
        result = json.loads(reply.response(json.dumps({"text": text}).encode()))
        self.assertEqual(result["text"], value + " " + value + " {{SECRET_unknown1}}")

    def test_no_restore_from_another_request(self):
        a, first = self.mask("one.aliyuncs.com")
        b, second = self.mask("two.aliyuncs.com")
        self.assertNotEqual(a, b)
        with self.assertRaises(OSError):
            second.response(json.dumps({"text": a}).encode())
        self.assertEqual(json.loads(first.response(json.dumps({"text": a}).encode()))["text"],
                         "one.aliyuncs.com")

    def test_protocol_fields_and_tool_arguments(self):
        host = "tool.aliyuncs.com"
        body = {
            "model": host, "tools": [{"functionDeclarations": [{"name": host, "description": host}]}],
            "contents": [{"parts": [
                {"inlineData": {"data": host, "mimeType": "image/png"}},
                {"functionCall": {"name": "run", "args": {"url": host, "name": host}}},
                {"thoughtSignature": host, "text": "signed"},
            ]}],
        }
        response = self.engine.mask(body)
        parts = body["contents"][0]["parts"]
        fn = body["tools"][0]["functionDeclarations"][0]
        self.assertEqual(body["model"], host)
        self.assertEqual(fn["name"], host)
        self.assertEqual(parts[0]["inlineData"]["data"], host)
        self.assertEqual(parts[2]["thoughtSignature"], host)
        alias = fn["description"]
        self.assertNotEqual(host, alias)
        self.assertEqual(parts[1]["functionCall"]["args"], {"url": alias, "name": alias})
        out = response.response(json.dumps({"candidates": [{"content": {"parts": parts}}]}).encode())
        args = json.loads(out)["candidates"][0]["content"]["parts"][1]["functionCall"]["args"]
        self.assertEqual(args, {"url": host, "name": host})

    def test_openai_multiline_json_tool_arguments(self):
        value = "-----BEGIN PRIVATE KEY-----\nexample\n-----END PRIVATE KEY-----"
        alias, reply = self.mask(value)
        args = json.dumps({"data": alias})
        wire = b""
        for piece in (args[:16], args[16:]):
            call = {"index": 0, "function": {"arguments": piece}}
            wire += frame({"choices": [{"index": 0, "delta": {"tool_calls": [call]}}]})
        wire += b"data: [DONE]\n\n"
        result = b"".join(reply.stream(SmallReads(wire)))
        self.assertTrue(result.endswith(b"data: [DONE]\n\n"))
        assembled = "".join(o["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
                            for o in events(result))
        self.assertEqual(json.loads(assembled), {"data": value})

    def test_vertex_fragments_long_prompt_and_heartbeat(self):
        host = "end.aliyuncs.com"
        text = ("plain text\n" * 7000) + host
        masked, reply = self.mask(text)
        self.assertNotIn(host, masked)
        alias = masked.splitlines()[-1]

        def vertex(piece):
            return frame({"candidates": [{"index": 0, "content": {"parts": [{"text": piece}]}}]})

        wire = vertex("结果 " + alias[:7]) + b": keepalive\n\n" + vertex(alias[7:])
        result = b"".join(reply.stream(SmallReads(wire)))
        self.assertIn(b": keepalive", result)
        joined = "".join(o["candidates"][0]["content"]["parts"][0]["text"] for o in events(result))
        self.assertEqual(joined, "结果 " + host)

    def test_cold_cache_offline_does_not_fetch(self):
        with magpie.Engine({"HOME": self.env["HOME"]}, offline=True) as empty:
            self.assertFalse(empty.cached)
            self.assertIsNone(empty.mask(user("Qwen 阿里云 u.aliyuncs.com")))
            self.assertFalse(empty.model_running)
            self.assertFalse((Path(self.env["HOME"]) / ".cache/agymr" / magpie._GUARD).exists())

    def test_contextual_model_and_agy_wrapper(self):
        with magpie.Engine(dict(os.environ, AGYMR_GUARD="1"), offline=True) as engine:
            if not engine.cached:
                self.skipTest("AstrLink Guard not cached")
            secret = "CanaryFalcon82!"
            text = f"The password for my database is {secret} and the username is local."
            self.assertIsNone(self.engine.mask(user(text)))
            prompt = f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nclock"
            body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
            self.assertEqual(magpie._user_prompt(body), text)
            response = engine.mask(body)
            self.assertNotIn(secret, str(body))
            restored = json.loads(response.response(json.dumps(body).encode()))
            self.assertEqual(restored["contents"][0]["parts"][0]["text"], prompt)
            followup = user(secret)
            reply = engine.mask(followup)
            self.assertNotIn(secret, str(followup))
            reply.close()


class TestHints(unittest.TestCase):
    def test_openai_tool_output_preserves_cached_prefix(self):
        payload = {"messages": [{"role": "system", "content": "original"},
                                {"role": "tool", "content": "tool.aliyuncs.com"}]}
        masking.Masking(b"test").request(payload)
        self.assertEqual(payload["messages"][0]["content"], "original")
        self.assertIn("placeholders", payload["messages"][1]["content"])

    def test_vertex_first_hit_in_tool_output_keeps_result_parts_intact(self):
        host = "tool.aliyuncs.com"
        for field, key in [("functionResponse", "systemInstruction"),
                           ("function_response", "system_instruction")]:
            with self.subTest(field=field):
                parts = [{field: {"name": "run", "id": ident, "response": {"output": output}}}
                         for ident, output in [("a", "OK"), ("b", host)]]
                body = {key: {"parts": [{"text": "original"}]},
                        "contents": [{"role": "user", "parts": parts}]}
                mask = masking.Masking(b"test")
                self.assertTrue(mask.request(body))
                self.assertEqual(body[key]["parts"][0], {"text": "original"})
                self.assertEqual(len(body[key]["parts"]), 2)
                self.assertIn("placeholders", body[key]["parts"][1]["text"])
                parts = body["contents"][0]["parts"]
                self.assertEqual([list(p) for p in parts], [[field], [field]])
                self.assertEqual([p[field]["id"] for p in parts], ["a", "b"])
                self.assertEqual(parts[1][field]["response"]["output"], mask.mask(host))


class TestSharedRules(unittest.TestCase):
    """Exercise the same log samples through the fallback and the shipped worker."""

    def engines(self):
        yield "python", masking.Masking(b"test")
        if magpie.SUPPORTED:
            with tempfile.TemporaryDirectory() as home, magpie.Engine(
                {"HOME": home, "AGYMR_GUARD": "0"}, offline=True
            ) as engine:
                yield "magpie", engine

    @staticmethod
    def apply_mask(engine, body):
        if isinstance(engine, masking.Masking):
            # Like the proxy, keep Python reverse maps local to one request.
            request = masking.Masking(engine.key)
            return request if request.request(body, count_tokens=True) else None
        return engine.mask(body)

    def test_registered_substrings_in_resumed_history(self):
        # Deliberately embed each term in a longer token with no word boundary.
        words = [*rules.TERMS, "@alibaba-inc.com", "amf.thedevlabel.site", "alibaba-inc.net"]
        log = "\n".join("pre_" + w.swapcase() + "post" for w in words)
        for name, engine in self.engines():
            for body in [
                {"messages": [{"role": "tool", "content": log}, {"role": "user", "content": "继续"}]},
                {"contents": [{"parts": [{"functionResponse": {"response": {"output": log}}}]}]},
            ]:
                with self.subTest(engine=name, protocol=next(iter(body))):
                    original = json.dumps(body)
                    reply = self.apply_mask(engine, body)
                    self.assertIsNotNone(reply)
                    masked = json.dumps(body, ensure_ascii=False)
                    self.assertEqual(masked.count("pre_{{"), len(words))
                    self.assertEqual(masked.count("}}post"), len(words))
                    self.assertEqual(json.loads(reply.response(masked.encode())), json.loads(original))

    def test_terms_with_credentials_and_similar_unlisted_text(self):
        text = "password=LongQoderSecret123\nQwen 阿里云 u.aliyuncs.com routifyXalibaba"
        for name, engine in self.engines():
            with self.subTest(engine=name):
                body = user(text)
                reply = self.apply_mask(engine, body)
                self.assertIsNotNone(reply)
                masked = body["messages"][0]["content"]
                self.assertEqual(masking._PLACEHOLDER.sub("MASK", masked),
                                 text.replace("LongQoderSecret123", "MASK"))
                self.assertEqual(json.loads(reply.response(json.dumps(body).encode())), user(text))

    def test_escaped_openai_arguments_keep_tool_identity(self):
        args = {"name": "QoderCLI", "data": "千问小助手", "path": "/cpfs01/user/demo"}
        for name, engine in self.engines():
            with self.subTest(engine=name):
                function = {"name": "qodercli", "arguments": json.dumps(args).replace("/", r"\/")}
                call = {"id": "qoder_01", "function": function}
                body = {"messages": [
                    {"role": "assistant", "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": call["id"], "content": "ok"},
                ]}
                reply = self.apply_mask(engine, body)
                self.assertIsNotNone(reply)
                masked = body["messages"][0]["tool_calls"][0]
                self.assertEqual(masked["id"], "qoder_01")
                self.assertEqual(body["messages"][1]["tool_call_id"], "qoder_01")
                self.assertEqual(masked["function"]["name"], "qodercli")
                self.assertEqual(len(masking._PLACEHOLDER.findall(masked["function"]["arguments"])), 3)
                restored = json.loads(reply.response(json.dumps(body).encode()))
                result = restored["messages"][0]["tool_calls"][0]["function"]["arguments"]
                self.assertEqual(json.loads(result), args)

    def test_vertex_tool_identity_is_distinct_from_result_data(self):
        for name, engine in self.engines():
            with self.subTest(engine=name):
                data = {"function": {"name": "qodercli", "id": "qoder_01"}}
                tool = {"name": "qodercli", "id": "qoder_01", "response": {"output": data}}
                body = {"contents": [{"parts": [{"functionResponse": tool}]}]}
                original = json.dumps(body)
                reply = self.apply_mask(engine, body)
                self.assertIsNotNone(reply)
                sent = body["contents"][0]["parts"][0]["functionResponse"]
                self.assertEqual((sent["name"], sent["id"]), ("qodercli", "qoder_01"))
                self.assertNotIn("qoder", str(sent["response"]))
                self.assertEqual(json.loads(reply.response(json.dumps(body).encode())), json.loads(original))

    def test_secret_ids_in_long_resumed_tool_results_without_guard(self):
        ids = ["secret-" + "Ab3d" * 4 + f"{i:04d}" for i in range(5)]
        # The runner contains a table of quoted values, without password=.
        section = "line of ordinary output\n" * 500
        text = section.join(json.dumps(v) for v in ids + ids[:1])
        for name, engine in self.engines():
            for wire in ("vertex", "openai"):
                with self.subTest(engine=name, wire=wire):
                    if wire == "vertex":
                        tool = {"name": "read_file", "response": {"output": text}}
                        body = {"contents": [
                            {"role": "user", "parts": [{"functionResponse": tool}]},
                            {"role": "user", "parts": [{"text": "继续"}]},
                        ]}
                    else:
                        body = {"messages": [{"role": "tool", "content": text},
                                             {"role": "user", "content": "继续"}]}
                    original = json.dumps(body)
                    reply = self.apply_mask(engine, body)
                    self.assertIsNotNone(reply)
                    masked = json.dumps(body)
                    self.assertNotIn("secret-", masked)
                    aliases = masking._PLACEHOLDER.findall(masked)
                    self.assertEqual(len(aliases), 6)
                    self.assertEqual(len(set(aliases)), 5)
                    self.assertEqual(aliases[0], aliases[-1])
                    self.assertEqual(json.loads(reply.response(masked.encode())), json.loads(original))

    def test_secret_id_boundaries(self):
        value = "secret-" + "Ab3d" * 5
        text = " ".join(["secret-id", value[:-1], value + "X", "my" + value, value + "_"])
        for name, engine in self.engines():
            with self.subTest(name=name):
                self.assertIsNone(self.apply_mask(engine, user(text)))
                body = user("标识符（" + value.upper() + "）")
                reply = self.apply_mask(engine, body)
                self.assertIsNotNone(reply)
                self.assertNotIn(value.upper(), str(body))
                self.assertEqual(json.loads(reply.response(json.dumps(body).encode())),
                                 user("标识符（" + value.upper() + "）"))

    def test_truncated_command_output_in_resumed_vertex_history(self):
        host = "sample." + "alibaba-inc" + ".com"
        line = ("allowlist host(s) ['" + host + "']").rjust(144)
        clipped = line[:140]
        self.assertTrue(clipped.endswith(".c"))
        log = "\r\n".join([clipped, clipped, line, clipped, "next"])
        for name, engine in self.engines():
            with self.subTest(name=name):
                result = {"name": "run_command", "response": {"output": log}}
                body = {"contents": [
                    {"role": "user", "parts": [{"functionResponse": result}]},
                    {"role": "user", "parts": [{"text": "<USER_REQUEST>\n继续\n</USER_REQUEST>"}]},
                ]}
                reply = self.apply_mask(engine, body)
                self.assertIsNotNone(reply)
                masked = body["contents"][0]["parts"][0]["functionResponse"]["response"]["output"]
                self.assertNotIn(host[:-2], masked)
                aliases = masking._PLACEHOLDER.findall(masked)
                self.assertEqual(len(aliases), 4)
                self.assertEqual(aliases[0], aliases[1])
                self.assertEqual(aliases[0], aliases[3])
                self.assertNotEqual(aliases[0], aliases[2])
                restored = reply.response(json.dumps({"text": masked}).encode())
                self.assertEqual(json.loads(restored)["text"], log)

    def test_clipped_suffixes_and_delimiters_in_openai_tool_output(self):
        for name, engine in self.engines():
            for base, endings in (
                ("api." + "alibaba-inc", ("c", "co", "n", "ne", "o", "or")),
                ("oss." + "aliyuncs", ("c", "co", "n", "ne", "o", "or")),
                ("-region.oss." + "aliyuncs", ("c", "co")),
                ("amf." + "thedevlabel", ("s", "si", "sit")),
            ):
                with self.subTest(name=name, base=base):
                    values = [base + "." + ending for ending in endings]
                    text = "\n".join(values) + "\r\n'" + values[0].upper() + "' " + values[-1] + "..."
                    body = {"messages": [{"role": "tool", "content": text}]}
                    reply = self.apply_mask(engine, body)
                    self.assertIsNotNone(reply)
                    masked = body["messages"][0]["content"]
                    self.assertNotIn(base, masked.lower())
                    self.assertEqual(len(masking._PLACEHOLDER.findall(masked)), len(values) + 2)
                    self.assertTrue(masked.endswith("..."))
                    restored = reply.response(json.dumps({"text": masked}).encode())
                    self.assertEqual(json.loads(restored)["text"], text)

    def test_similar_labels_files_and_unrelated_suffixes_are_preserved(self):
        text = "\n".join(["u.aliyuncs.com", "test." + "alipay" + ".co.uk",
                          "nott" + "aobao.c", "example.c", "app." + "aliyuncs" + ".cpp",
                          "app." + "aliyuncs" + ".config", "amf." + "thedevlabel" + ".silo",
                          "other." + "alibaba-inc" + ".news"])
        for name, engine in self.engines():
            with self.subTest(name=name):
                # A previous match must not turn a short suffix into a
                # remembered value that can match inside a different host.
                probe = user("test." + "alipay" + ".co")
                reply = self.apply_mask(engine, probe)
                self.assertIsNotNone(reply)
                self.assertEqual(json.loads(reply.response(json.dumps(probe).encode())),
                                 user("test." + "alipay" + ".co"))
                body = user(text)
                self.assertIsNone(self.apply_mask(engine, body))
                self.assertEqual(body, user(text))
