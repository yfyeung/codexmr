import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codexmr.cli import inspect_args, launch


class CommandTests(unittest.TestCase):
    def test_options_and_passthrough(self):
        self.assertEqual(inspect_args(["-C", "login", "--profile=chosen", "exec", "--", "--help"]),
                         (["exec", None], {"-C", "--profile"}))
        self.assertEqual(inspect_args(["-c", "x=1", "debug", "models", "--bundled"]),
                         (["debug", "models"], {"-c", "--bundled"}))
        self.assertEqual(inspect_args(["-mone", "exec", "-ptwo", "prompt"]),
                         (["exec", None], {"-m", "-p"}))

    def test_version_needs_only_the_global_client_and_rebinds_on_upgrade(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            exe = root / "codex"
            options = {"PATH": str(root), "CODEXMR_PREFIX": str(root / "mr")}
            with patch.dict(os.environ, options):
                for exit_status in (0, 19):
                    exe.write_text(f"#!/bin/sh\nexit {exit_status}\n")
                    exe.chmod(0o755)
                    self.assertEqual(launch(["--version"]), exit_status)
            self.assertFalse((root / "mr").exists())
