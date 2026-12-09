import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from codexmr.catalog import global_codex, merge_catalog


class CatalogTests(unittest.TestCase):
    def test_global_upgrade_and_gateway_extensions(self):
        def row(slug, **fields):
            return {"slug": slug, "visibility": "list", **fields}
        served = {"models": [row("codex-upstream/a"), row("other/b"),
                             row("codex-upstream/private")]}
        native = {"models": [row("a", supported_reasoning_levels=["ultra"], upgrade={"model": "b"}),
                             row("b", default_reasoning_level="high"), row("hidden", visibility="hide")]}
        rows = merge_catalog(served, native)["models"]
        self.assertEqual([r["slug"] for r in rows],
                         ["codex-upstream/a", "other/b", "codex-upstream/private", "codex-upstream/b"])
        self.assertEqual(rows[0]["supported_reasoning_levels"], ["ultra"])
        self.assertEqual(rows[0]["upgrade"]["model"], "codex-upstream/b")
        self.assertEqual(rows[1:3], served["models"][1:3])
        self.assertEqual(native["models"][0]["upgrade"]["model"], "b")
        self.assertEqual(merge_catalog({"models": [row("other/b")]}, native)["models"], [row("other/b")])

    def test_global_path_re_resolved(self):
        with tempfile.TemporaryDirectory() as folder:
            prefix = Path(folder)
            private, a, b = [prefix / p / "codex" for p in ("payload/codex/bin", "a", "b")]
            for exe in (private, a, b):
                exe.parent.mkdir(parents=True)
                exe.touch(mode=0o755)
            for exe in (a, b):
                with patch.dict(os.environ, PATH=os.pathsep.join(map(str, (private.parent, exe.parent)))):
                    self.assertEqual(global_codex(prefix), str(exe))
