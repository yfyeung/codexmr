import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codexmr import state
from codexmr.cli import extract_key, inspect_args, launch


class CommandTests(unittest.TestCase):
    def test_key_syntax_and_end_of_options(self):
        self.assertEqual(extract_key(["--key", "sample", "exec", "task"]), ("sample", ["exec", "task"]))
        self.assertEqual(extract_key(["exec", "--key=abc=123", "--", "--key=fake"]),
                         ("abc=123", ["exec", "--", "--key=fake"]))
        args = ["--profile=mine", "exec", "explain --key", "--", "--key", "literal"]
        self.assertEqual(extract_key(args), (None, args))

    def test_invalid_key_never_reaches_codex_or_appears_in_errors(self):
        for args in (["--key"], ["--key="], ["--key", "--help"], ["--key", "secret value"],
                     ["--key", "secret", "--key=duplicate"]):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "--key") as error:
                launch(args)
            self.assertNotIn("secret", str(error.exception))

    def test_first_run_key_stays_in_proxy_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            prefix = Path(folder) / "mr"
            env = {"CODEXMR_PREFIX": str(prefix), "CODEX_HOME": folder + "/home",
                   "MODELROUTER_API_KEY": "from-env", "CODEXMR_GUARD": "0",
                   "MAGPIE_CODEXMR_KEY": "local"}
            with (patch.dict(os.environ, env), patch("codexmr.cli.global_codex", return_value="codex"),
                  patch("codexmr.cli.refresh", return_value={"models": []}) as refresh,
                  patch("codexmr.cli.run_client", return_value=17) as client):
                self.assertEqual(launch(["--key=only-this-session", "exec", "task"]), 17)
                self.assertEqual(refresh.call_args.args[1]["key"], "only-this-session")
                cmd, client_env = client.call_args.args
                self.assertEqual(cmd[-2:], ["exec", "task"])
                self.assertIn('model_provider="magpie_mr"', cmd)
                self.assertNotIn("--profile", cmd)
                self.assertNotIn("only-this-session", str(cmd))
                self.assertNotIn("only-this-session", client_env.values())
                self.assertNotIn("MODELROUTER_API_KEY", client_env)
                self.assertEqual(client_env["MAGPIE_CODEXMR_KEY"], "local")
                self.assertFalse((prefix / "config").exists())
                self.assertFalse((prefix / "payload").exists())
                self.assertFalse(refresh.call_args.args[2].parent.exists())
                self.assertEqual(list(Path(env["CODEX_HOME"]).iterdir()), [])

    def test_offline_filter_check_is_independent_of_codex_and_credentials(self):
        with (patch("codexmr.cli.global_codex") as codex, patch.object(state, "session") as session,
              patch("codexmr.filter.check", return_value=True) as check):
            self.assertEqual(launch(["--codexmr-check-filter", "wordlist.xlsx"]), 0)
            check.assert_called_once_with(state.default_prefix(), "wordlist.xlsx")
            check.return_value = False
            with self.assertRaises(RuntimeError):
                launch(["--codexmr-check-filter"])
            codex.assert_not_called()
            session.assert_not_called()

    def test_key_does_not_leak_to_passthrough_commands(self):
        with (patch("codexmr.cli.global_codex", return_value="codex"), patch.object(state, "session") as session,
              patch("codexmr.cli.run_client", return_value=0) as client):
            for args in (["--version"], ["login"], ["debug", "models", "--bundled"]):
                self.assertEqual(launch(["--key", "fixture", *args]), 0)
                self.assertEqual(client.call_args.args[0], ["codex", *args])
            session.assert_not_called()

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
