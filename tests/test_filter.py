"""Offline tests against the exact worker distributed in the wheel."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from codexmr import filter, rules


class SmallReads(io.BytesIO):
    def read1(self, size):
        return super().read1(7)


class TestFilter(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def engine(self, **settings):
        return self.enterContext(filter.Engine(self.root, settings, offline=True))

    def test_legacy_custom_rules_exceptions_actions_and_disabled(self):
        path = Path(filter.__file__).with_name("assets") / "settings.json"
        previous = json.loads(path.read_text(encoding="utf-8"))
        previous["redactRules"].append({"kind": "CUSTOM", "regex": "ExampleTest[0-9]+"})
        previous["redactAllow"] += ["ExampleTest02", rules.TERMS[6]]
        previous.update(redactWords=["ExactSample"], redactWordsWhole=True, redactModelOff=True)
        saved = deepcopy(previous)
        original = "ExampleTest01 ExampleTest02 ExactSample exactsample abcExactSample"
        original += " " + rules.TERMS[6] + " pre" + rules.TERMS[8].upper() + "post"
        body = {"input": original}
        disabled = self.engine(redact=False)
        self.assertIsNone(disabled.mask(body))
        self.assertIsNone(disabled.process)
        worker = self.engine(**previous)
        reply = worker.mask(body)
        self.assertEqual(saved, previous)
        self.assertFalse((self.root / "config").exists())
        self.assertNotIn("ExampleTest01", body["input"])
        self.assertIn("{{CUSTOM_", body["input"])
        self.assertIn("ExampleTest02 {{TERM_", body["input"])
        self.assertIn(" exactsample abcExactSample " + rules.TERMS[6] + " pre{{TERM_", body["input"])
        self.assertEqual(json.loads(reply.response(json.dumps(body).encode()))["input"], original)
        blocking = self.engine(redactActions={"CUSTOM": "block"}, **previous)
        with self.assertRaisesRegex(OSError, "blocked"):
            blocking.mask({"input": "ExampleTest01"})

    def test_nested_arguments_signatures_and_ids(self):
        args = {"name": rules.TERMS[2], "path": "/cpfs01/user/sample", "kept": "plain"}
        name = rules.TERMS[6]
        protected = {"type": "reasoning", "encrypted_content": name, "id": "rs_" + name}
        body = {"input": [deepcopy(protected), {"type": "function_call", "name": name, "call_id": name,
                                               "arguments": json.dumps(args).replace("/", r"\/")}]}
        reply = self.engine().mask(body)
        self.assertEqual(body["input"][0], protected)
        call = body["input"][1]
        self.assertEqual((call["call_id"], call["name"]), (name, name))
        self.assertEqual(call["arguments"].count("{{TERM_"), 2)
        restored = json.loads(reply.response(json.dumps(body).encode()))
        self.assertEqual(json.loads(restored["input"][1]["arguments"]), args)

    def test_fragmented_responses_deltas_and_request_isolation(self):
        worker = self.engine()
        body = {"input": "demo.aliyuncs.com"}
        first = worker.mask(body)
        token = body["input"]
        other = worker.mask({"input": "different.aliyuncs.com"})
        with self.assertRaisesRegex(OSError, "blocked"):
            other.response(json.dumps({"text": token}).encode())
        other.close()
        wire = b""
        for part in (token[:1], token[1:7], token[7:-1], token[-1:]):
            frame = {"type": "response.output_text.delta", "item_id": "it", "output_index": 0,
                     "content_index": 0, "delta": part}
            wire += b"data: " + json.dumps(frame).encode() + b"\n\n"
        output = b"".join(first.stream(SmallReads(wire)))
        first.close()
        self.assertEqual("".join(json.loads(x[5:])["delta"] for x in output.splitlines()
                                 if x.startswith(b"data:")), "demo.aliyuncs.com")

    def test_invalid_rule_fails_before_any_request(self):
        for expression in ("[", "x" * 301, ".*"):
            with self.subTest(length=len(expression)), self.assertRaises(OSError):
                self.engine(redactRules=[{"kind": "INVALID", "regex": expression}])
        prompt = {"input": [{"role": "user", "content": "old"}, {"role": "user", "content": [
            {"type": "input_text", "text": "latest"}, {"type": "input_image", "image_url": "data:"}]}]}
        self.assertEqual(filter._user_prompt(prompt), "latest")

    def test_offline_cold_cache_and_closed_worker(self):
        worker = self.engine()
        self.assertFalse(worker.cached)
        self.assertIsNone(worker.mask({"input": "ordinary user text"}))
        self.assertFalse((self.root / "cache" / filter._GUARD).exists())
        worker.close()
        with self.assertRaises(OSError):
            worker.mask({"input": "ordinary user text"})
        with patch.dict("os.environ", CODEXMR_GUARD="0"), patch.object(filter, "_cached") as cached:
            self.engine()
            cached.assert_not_called()

    def test_self_check_including_readded_entry_without_echoing_terms(self):
        path = self.root / "sample.xlsx"
        with ZipFile(path, "w") as book:
            book.writestr("xl/worksheets/sheet1.xml", """<worksheet xmlns="urn:x"><sheetData>
            <row><c r="C2" t="inlineStr"><is><t>Qoder</t></is></c>
                 <c r="D2" t="inlineStr"><is><t>已移除</t></is></c></row>
            <row><c r="C3" t="inlineStr"><is><t>qoder</t></is></c>
                 <c r="D3" t="inlineStr"><is><t>已入库</t></is></c></row>
            </sheetData></worksheet>""")
        with redirect_stdout(io.StringIO()) as report:
            self.assertTrue(filter.check(self.root, path))
            self.assertTrue(filter.check(self.root))
        self.assertIn("1 matches, 0 exceptions", report.getvalue())
        self.assertNotIn("qoder", report.getvalue().casefold())
        self.assertFalse((self.root / "config").exists())
