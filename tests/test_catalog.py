import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from codexmr.catalog import global_codex, merge_catalog, refresh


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

    def test_refresh_merges_local_provider_without_network_or_keys(self):
        native = {"models": [
            {"slug": "new", "visibility": "list", "display_name": "New", "upgrade": {"model": "old"}},
            {"slug": "old", "visibility": "list", "default_reasoning_level": "high"},
            {"slug": "hidden", "visibility": "hide"},
        ]}
        provider = {"models": ["old", "codex-upstream/old", "private"], "key": "secret-fixture"}
        with (tempfile.TemporaryDirectory() as folder,
              patch.dict(os.environ, {"MODELROUTER_API_KEY": "secret-fixture"}),
              patch("codexmr.catalog.subprocess.run") as run):
            cache = Path(folder) / 'cache/catalog.json'
            run.return_value.stdout = json.dumps(native).encode()
            result = refresh("codex", provider, cache)
            self.assertEqual(run.call_args.args[0], ["codex", "debug", "models", "--bundled"])
            self.assertNotIn("MODELROUTER_API_KEY", run.call_args.kwargs["env"])
            self.assertNotIn("secret-fixture", cache.read_text())
            self.assertEqual(json.loads(cache.read_text()), result)
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            rows = result["models"]
            self.assertEqual([r["slug"] for r in rows],
                             ["codex-upstream/old", "codex-upstream/private", "codex-upstream/new"])
            self.assertEqual(rows[0]["default_reasoning_level"], "high")
            self.assertEqual(rows[1]["display_name"], "private")
            self.assertIsNone(rows[1]["upgrade"])
            self.assertEqual(rows[2]["upgrade"]["model"], "codex-upstream/old")
            self.assertEqual(len(refresh("codex", {}, cache)["models"]), 2)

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
