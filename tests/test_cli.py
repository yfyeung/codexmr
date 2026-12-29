"""Unit tests for agymr CLI discovery, URL normalization, per-model API keys, and CLI grammar parity."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agymr.cli import (
    DEFAULT_BASE_URL,
    DEFAULT_MODELS,
    DEFAULT_OPENAI_BASE_URL,
    DEFAULT_VERTEX_BASE_URL,
    AgymrError,
    build_agy_env,
    main,
    mask_secret,
    normalize_gateway_url,
    resolve_agy_binary,
    resolve_api_key,
    resolve_model_api_keys,
)


def _make_executable(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestNormalizeGatewayUrl(unittest.TestCase):
    def test_default_url_is_vertex(self) -> None:
        self.assertEqual(DEFAULT_BASE_URL, DEFAULT_VERTEX_BASE_URL)
        self.assertEqual(normalize_gateway_url(DEFAULT_BASE_URL), DEFAULT_VERTEX_BASE_URL)

    def test_strips_v1_v1beta_and_chat_completions(self) -> None:
        self.assertEqual(
            normalize_gateway_url(
                "https://mr-gateway-pub.alibaba-inc.com/protocol/openai/v1/chat/completions"
            ),
            DEFAULT_OPENAI_BASE_URL,
        )
        self.assertEqual(
            normalize_gateway_url("https://mr-gateway-pub.alibaba-inc.com/protocol/openai/v1/"),
            DEFAULT_OPENAI_BASE_URL,
        )
        self.assertEqual(
            normalize_gateway_url("https://mr-gateway-pub.alibaba-inc.com/protocol/vertex/v1beta/"),
            DEFAULT_VERTEX_BASE_URL,
        )

    def test_auto_appends_protocol_for_modelrouter_hosts(self) -> None:
        self.assertEqual(
            normalize_gateway_url("https://mr-gateway-pub.alibaba-inc.com"),
            DEFAULT_VERTEX_BASE_URL,
        )
        self.assertEqual(
            normalize_gateway_url("https://routify.alibaba-inc.com/", default_protocol="openai"),
            "https://routify.alibaba-inc.com/protocol/openai",
        )

    def test_preserves_third_party_host(self) -> None:
        self.assertEqual(
            normalize_gateway_url("https://api.example.com/v1/chat/completions"),
            "https://api.example.com",
        )

    def test_rejects_invalid_url(self) -> None:
        with self.assertRaises(AgymrError):
            normalize_gateway_url("not-a-url")


class TestResolveAgyBinary(unittest.TestCase):
    def test_unwraps_shell_launcher_and_follows_current_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            v1 = _make_executable(
                home / ".local/opt/google-antigravity/1.5.27/agy",
                b"\x7fELF-fake-v1",
            )
            current_link = home / ".local/opt/google-antigravity/current"
            current_link.symlink_to("1.5.27")

            wrapper = _make_executable(
                home / ".config/antigravity-modelrouter/launch-agy",
                b'#!/bin/sh\nbinary="$HOME/.local/opt/google-antigravity/current/agy"\nexec "$binary" "$@"\n',
            )
            bin_dir = home / ".local/bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "agy").symlink_to(wrapper)

            env = {"HOME": str(home), "PATH": str(bin_dir)}
            resolved = resolve_agy_binary(env)
            self.assertEqual(resolved, home / ".local/opt/google-antigravity/current/agy")
            self.assertEqual(resolved.resolve(), v1.resolve())

            # Simulate upgrading agy: switch `current` symlink to 1.6.0.
            v2 = _make_executable(
                home / ".local/opt/google-antigravity/1.6.0/agy",
                b"\x7fELF-fake-v2",
            )
            current_link.unlink()
            current_link.symlink_to("1.6.0")

            upgraded = resolve_agy_binary(env)
            self.assertEqual(upgraded.resolve(), v2.resolve())

    def test_prefers_native_binary_directly_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bin_dir = home / "bin"
            native = _make_executable(bin_dir / "agy", b"\x7fELF-native")
            env = {"HOME": str(home), "PATH": str(bin_dir)}
            self.assertEqual(resolve_agy_binary(env), native)

    def test_explicit_override_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = _make_executable(Path(tmp) / "custom-agy", b"\x7fELF-custom")
            env = {"AGYMR_AGY_BIN": str(custom), "PATH": ""}
            self.assertEqual(resolve_agy_binary(env), custom)

    def test_raises_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp, "PATH": tmp}
            if not any(
                Path(p).exists()
                for p in ("/usr/local/bin/agy", "/opt/google-antigravity/current/agy")
            ):
                with self.assertRaises(AgymrError):
                    resolve_agy_binary(env)


class TestEnvAndKey(unittest.TestCase):
    def test_model_specific_default_keys(self) -> None:
        env = {
            "MODELROUTER_API_KEY": "sk-generic",
            "MODELROUTER_API_KEY_OMNI": "sk-carbon-omni",
            "MODELROUTER_API_KEY_CUA": "sk-neon-cua",
            "MODELROUTER_API_KEY_A": "sk-alpha",
        }
        for carbon_id in (
            "vertex_ai.gemini-4-carbon",
            "gemini-4-carbon",
            "gemini-4-carbon-high",
            "gemini-4-carbon-low",
        ):
            self.assertEqual(
                resolve_api_key(env, model=carbon_id, allow_shell_fallback=False),
                ("MODELROUTER_API_KEY_OMNI", "sk-carbon-omni"),
            )
        for neon_id in (
            "gemini-4-neon",
            "gemini-4-neon-xhigh",
            "gemini-4-neon-high",
            "gemini-4-neon-low",
        ):
            self.assertEqual(
                resolve_api_key(env, model=neon_id, allow_shell_fallback=False),
                ("MODELROUTER_API_KEY_CUA", "sk-neon-cua"),
            )

        pairs = resolve_model_api_keys(env, allow_shell_fallback=False)
        self.assertEqual(
            pairs,
            {
                "carbon": ("MODELROUTER_API_KEY_OMNI", "sk-carbon-omni"),
                "neon": ("MODELROUTER_API_KEY_CUA", "sk-neon-cua"),
            },
        )

    def test_fallback_precedence_when_model_specific_env_is_unset(self) -> None:
        env = {
            "MODELROUTER_API_KEY_Z": "last",
            "MODELROUTER_API_KEY_CUA": "cua",
            "MODELROUTER_API_KEY_A": "first",
            "MODELROUTER_API_KEY": "primary",
            "MODELROUTER_API_KEY_OMNI": "omni",
        }
        for expected in (
            "MODELROUTER_API_KEY_OMNI",
            "MODELROUTER_API_KEY",
            "MODELROUTER_API_KEY_CUA",
            "MODELROUTER_API_KEY_A",
            "MODELROUTER_API_KEY_Z",
        ):
            with self.subTest(expected=expected):
                self.assertEqual(resolve_api_key(env, allow_shell_fallback=False), (expected, env[expected]))
                env[expected] = ""

    def test_exact_override_even_when_default_exists(self) -> None:
        env = {
            "MODELROUTER_API_KEY_OMNI": "omni",
            "MODELROUTER_API_KEY_CUA": "cua",
            "AGYMR_API_KEY_ENV": "CUSTOM_KEY",
        }
        with self.assertRaisesRegex(AgymrError, "CUSTOM_KEY"):
            resolve_api_key(env, model="gemini-4-neon", allow_shell_fallback=False)
        env["CUSTOM_KEY"] = "custom"
        self.assertEqual(
            resolve_api_key(env, model="gemini-4-neon", allow_shell_fallback=False),
            ("CUSTOM_KEY", "custom"),
        )
        self.assertEqual(
            resolve_model_api_keys(env, allow_shell_fallback=False),
            {"carbon": ("CUSTOM_KEY", "custom"), "neon": ("CUSTOM_KEY", "custom")},
        )

    def test_prefix_only_and_newline_validation(self) -> None:
        env = {"OTHER_MODELROUTER_API_KEY": "ignored", "MODELROUTER_API": "ignored"}
        with self.assertRaises(AgymrError):
            resolve_api_key(env, allow_shell_fallback=False)
        env["MODELROUTER_API_KEY2"] = "first\nsecond"
        with self.assertRaisesRegex(AgymrError, "MODELROUTER_API_KEY2 contains invalid newline"):
            resolve_api_key(env, allow_shell_fallback=False)

    def test_shell_lookup_resolves_both_omni_and_cua_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bashrc = Path(tmp) / ".bashrc"
            env = {"HOME": tmp, "SHELL": "/bin/bash", "PATH": "/usr/bin:/bin"}
            bashrc.write_text(
                'echo "noisy banner from bashrc"\n'
                "MODELROUTER_API_KEY_OMNI='sk-shell-omni'\n"
                "MODELROUTER_API_KEY_CUA='sk-shell-cua'\n"
                "CUSTOM_KEY='custom value'\n",
                encoding="utf-8",
            )
            self.assertEqual(
                resolve_api_key(env, model="vertex_ai.gemini-4-carbon"),
                ("MODELROUTER_API_KEY_OMNI", "sk-shell-omni"),
            )
            self.assertEqual(
                resolve_api_key(env, model="gemini-4-neon"),
                ("MODELROUTER_API_KEY_CUA", "sk-shell-cua"),
            )
            self.assertEqual(
                resolve_model_api_keys(env),
                {
                    "carbon": ("MODELROUTER_API_KEY_OMNI", "sk-shell-omni"),
                    "neon": ("MODELROUTER_API_KEY_CUA", "sk-shell-cua"),
                },
            )
            self.assertEqual(
                resolve_api_key({**env, "AGYMR_API_KEY_ENV": "CUSTOM_KEY"}),
                ("CUSTOM_KEY", "custom value"),
            )

    def test_resolve_api_key_missing(self) -> None:
        with self.assertRaises(AgymrError):
            resolve_api_key({}, allow_shell_fallback=False)

    def test_build_agy_env_defaults_to_vertex_and_replaces_inherited_gateway(self) -> None:
        inherited = {
            "PATH": os.environ.get("PATH", ""),
            "AGY_LLM_GATEWAY_URL": "http://127.0.0.1:9999",
            "AGY_LLM_GATEWAY_API_KEY": "old-key",
            "AGY_LLM_GATEWAY_PROXY_URL": "http://proxy",
            "AGY_LLM_GATEWAY_WIRE_PROTOCOL": "openai",
            "AGY_LLM_GATEWAY_MODELS": "gemini-4-neon-xhigh",
            "AGY_LLM_GATEWAY_EXTRA_MODELS": "gemini-4-carbon",
        }
        built = build_agy_env(inherited, api_key="sk-omni-secret")
        self.assertEqual(built["AGY_LLM_GATEWAY_URL"], DEFAULT_VERTEX_BASE_URL)
        self.assertNotIn("AGY_LLM_GATEWAY_WIRE_PROTOCOL", built)
        self.assertEqual(built["AGY_LLM_GATEWAY_API_KEY"], "sk-omni-secret")
        self.assertEqual(built["AGY_LLM_GATEWAY_MODELS"], DEFAULT_MODELS)
        models = built["AGY_LLM_GATEWAY_MODELS"].split(",")
        for base in ("gemini-4-carbon", "vertex_ai.gemini-4-carbon"):
            self.assertNotIn(base, models)
            for effort in ("high", "medium", "low"):
                self.assertIn(f"{base}-{effort}", models)
        self.assertEqual(len(models), len(set(models)))
        self.assertEqual(len(models), 10)
        self.assertNotIn("AGY_LLM_GATEWAY_EXTRA_MODELS", built)
        self.assertNotIn("AGY_LLM_GATEWAY_PROXY_URL", built)

    def test_build_agy_env_openai_protocol_and_url_inference(self) -> None:
        explicit_openai = build_agy_env({"AGYMR_WIRE_PROTOCOL": "openai"}, api_key="sk-test")
        self.assertEqual(explicit_openai["AGY_LLM_GATEWAY_URL"], DEFAULT_OPENAI_BASE_URL)
        self.assertEqual(explicit_openai["AGY_LLM_GATEWAY_WIRE_PROTOCOL"], "openai")
        self.assertEqual(explicit_openai["AGY_LLM_GATEWAY_MODELS"], DEFAULT_MODELS)

        inferred_openai = build_agy_env(
            {"AGYMR_BASE_URL": "https://mr-gateway-pub.alibaba-inc.com/protocol/openai"},
            api_key="sk-test",
        )
        self.assertEqual(inferred_openai["AGY_LLM_GATEWAY_URL"], DEFAULT_OPENAI_BASE_URL)
        self.assertEqual(inferred_openai["AGY_LLM_GATEWAY_WIRE_PROTOCOL"], "openai")

    def test_custom_models_replace_defaults(self) -> None:
        env = build_agy_env({"AGYMR_MODELS": "custom-model"}, api_key="sk-test")
        self.assertEqual(env["AGY_LLM_GATEWAY_MODELS"], "custom-model")

    def test_custom_carbon_bases_expand_into_one_effort_family(self) -> None:
        for base in ("gemini-4-carbon", "vertex_ai.gemini-4-carbon"):
            with self.subTest(base=base):
                env = build_agy_env({
                    "AGYMR_MODELS": f"custom-model, {base} ,{base}-low"
                }, api_key="test-key")
                self.assertEqual(env["AGY_LLM_GATEWAY_MODELS"].split(","), [
                    "custom-model", f"{base}-high", f"{base}-medium", f"{base}-low",
                ])

    def test_legacy_catalog_removes_duplicate_base_rows_and_empty_entries(self) -> None:
        env = build_agy_env({
            "AGYMR_MODELS": f" ,{DEFAULT_MODELS},gemini-4-carbon,vertex_ai.gemini-4-carbon,,gemini-4-neon,"
        }, api_key="test-key")
        self.assertEqual(env["AGY_LLM_GATEWAY_MODELS"], DEFAULT_MODELS)
        env = build_agy_env({"AGYMR_MODELS": "gemini-4-neon"}, api_key="test-key")
        self.assertEqual(set(env["AGY_LLM_GATEWAY_MODELS"].split(",")),
                         {f"gemini-4-neon-{e}" for e in ("low", "medium", "high", "xhigh")})

    def test_mask_secret(self) -> None:
        masked = mask_secret("sk-1234567890abcdef")
        self.assertTrue(masked.startswith("sk-***cdef"))
        self.assertNotIn("1234567890ab", masked)


@unittest.skipUnless(os.name == "posix", "detached process groups require POSIX")
class TestDetach(unittest.TestCase):
    def test_job_outlives_launcher_and_locks_its_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "job.log"
            release = Path(tmp) / "release"
            env = {"PATH": os.environ["PATH"], "HOME": tmp,
                   "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                   "AGY_LLM_GATEWAY_URL": "http://127.0.0.1:1/private",
                   "AGY_LLM_GATEWAY_API_KEY": "session-key"}
            script = """
import json, os, sys, time
assert os.getsid(0) == os.getpid() == os.getpgrp()
assert sys.stdin.read() == ''
assert not any(k.startswith('AGY_LLM_GATEWAY_') for k in os.environ)
deadline = time.monotonic() + 5
while not os.path.exists("release") and time.monotonic() < deadline:
    time.sleep(.01)
print(json.dumps([os.getpid(), *sys.argv[1:]]), file=sys.stderr)
"""
            args = ["--key", "literal arg", "--agymr-info", "$(false)"]
            cmd = [sys.executable, "-m", "agymr", "--agymr-detach", log.name, "--"]

            def launch(*command):
                return subprocess.run([*cmd, *command], env=env, cwd=tmp, timeout=3,
                                      capture_output=True, text=True, start_new_session=True)

            result = launch(sys.executable, "-c", script, *args)
            try:
                self.assertEqual(result.returncode, 0, result.stderr)
                pid = int(result.stdout)
                self.assertEqual(os.getsid(pid), pid)
                self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
                duplicate = launch(sys.executable, "-c", "print('duplicate')")
                self.assertNotEqual(duplicate.returncode, 0)
                self.assertIn("already using", duplicate.stderr)
            finally:
                release.touch()
            until = time.monotonic() + 2
            while not log.read_text().endswith("\n") and time.monotonic() < until:
                time.sleep(.01)
            self.assertEqual(json.loads(log.read_text()), [pid, *args])

    def test_missing_command_fails_without_starting_agy(self):
        for args in ([], ["file", "--"], ["file", "missing-separator", "program"]):
            with self.subTest(args=args), patch("agymr.cli.resolve_agy_binary") as resolve, \
                    patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exited:
                main(["--agymr-detach", *args])
            self.assertNotEqual(exited.exception.code, 0)
            resolve.assert_not_called()


class TestKeyOption(unittest.TestCase):
    def test_key_overrides_omni_and_cua_for_both_carbon_and_neon(self) -> None:
        env = {
            "MODELROUTER_API_KEY_OMNI": "sk-omni-env",
            "MODELROUTER_API_KEY_CUA": "sk-cua-env",
            "AGYMR_API_KEY_ENV": "CUSTOM_KEY",
            "CUSTOM_KEY": "from-env",
        }
        for option in (["--key", "sk-override"], ["--key=sk-override"]):
            for model_arg in ("gemini-4-carbon", "gemini-4-neon"):
                with self.subTest(option=option, model_arg=model_arg), patch.dict(os.environ, env, clear=True):
                    with patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
                         patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
                         self.assertRaises(SystemExit) as exited:
                        main(["--model", model_arg, *option, "-p", "hi", "--", "--key=literal"])
                    self.assertEqual(exited.exception.code, 0)
                    command, child_env = launch.call_args.args
                    self.assertEqual(
                        command,
                        ["/native/agy", "--model", model_arg, "-p", "hi", "--", "--key=literal"],
                    )
                    self.assertEqual(child_env["AGY_LLM_GATEWAY_API_KEY"], "sk-override")
                    self.assertIsNone(launch.call_args.kwargs["model_keys"])
                    self.assertEqual(dict(os.environ), env)

    def test_default_launch_passes_both_omni_and_cua_keys_to_proxy(self) -> None:
        env = {
            "MODELROUTER_API_KEY_OMNI": "sk-omni",
            "MODELROUTER_API_KEY_CUA": "sk-cua",
            "AGYMR_ACCOUNT_RETRY": "0",
        }
        # 1) Default Carbon launch
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
             self.assertRaises(SystemExit) as exited:
            main(["-p", "hi"])
        self.assertEqual(exited.exception.code, 0)
        _, child_env = launch.call_args.args
        self.assertEqual(child_env["AGY_LLM_GATEWAY_API_KEY"], "sk-omni")
        self.assertEqual(
            launch.call_args.kwargs["model_keys"],
            {"carbon": "sk-omni", "neon": "sk-cua"},
        )

        # 2) Explicit Neon launch without --key -> picks CUA as primary and passes both to proxy
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
             self.assertRaises(SystemExit) as exited:
            main(["--model", "gemini-4-neon-xhigh", "-p", "hi"])
        self.assertEqual(exited.exception.code, 0)
        _, child_env = launch.call_args.args
        self.assertEqual(child_env["AGY_LLM_GATEWAY_API_KEY"], "sk-cua")
        self.assertEqual(
            launch.call_args.kwargs["model_keys"],
            {"carbon": "sk-omni", "neon": "sk-cua"},
        )

    def test_key_is_not_consumed_when_used_as_flag_value_or_subcommand_arg(self) -> None:
        env = {"MODELROUTER_API_KEY_OMNI": "sk-env"}
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
             self.assertRaises(SystemExit) as exited:
            main(["-p", "--key"])
        self.assertEqual(exited.exception.code, 0)
        command, child_env = launch.call_args.args
        self.assertEqual(command, ["/native/agy", "-p", "--key"])
        self.assertEqual(child_env["AGY_LLM_GATEWAY_API_KEY"], "sk-env")

        with patch.dict(os.environ, {}, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("os.execvpe") as execvpe:
            main(["mcp", "add", "demo", "--", "server-bin", "--key", "sub-secret"])
        execvpe.assert_called_once()
        self.assertEqual(
            execvpe.call_args.args[1],
            ["/native/agy", "mcp", "add", "demo", "--", "server-bin", "--key", "sub-secret"],
        )

    def test_invalid_key_fails_without_echoing_or_using_fallback(self) -> None:
        for args in (["--key"], ["--key", "-p", "hi"], ["--key="], ["--key", "  "],
                     ["--key", "sk-secret\nline"], ["--key=sk-secret\rline"]):
            with self.subTest(args=args), patch("sys.stderr", new_callable=io.StringIO) as err:
                with patch("agymr.cli.resolve_api_key") as resolve, self.assertRaises(SystemExit) as exited:
                    main(args)
                self.assertNotEqual(exited.exception.code, 0)
                self.assertIn("--key", err.getvalue())
                self.assertNotIn("sk-secret", err.getvalue())
                resolve.assert_not_called()

    def test_info_shows_both_model_keys_or_masks_command_line_key(self) -> None:
        env = {
            "MODELROUTER_API_KEY_OMNI": "sk-omni-1111",
            "MODELROUTER_API_KEY_CUA": "sk-cua-2222",
        }
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", side_effect=AgymrError("missing")), \
             patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
            main(["--agymr-info"])
        self.assertEqual(exited.exception.code, 0)
        rendered = out.getvalue()
        self.assertIn("900s (unlimited retries)", rendered)
        self.assertIn("1s (fixed, honors longer Retry-After)", rendered)
        self.assertIn("agymr/retry.jsonl", rendered)
        self.assertIn("MODELROUTER_API_KEY_OMNI -> SET (sk-***1111", rendered)
        self.assertIn("MODELROUTER_API_KEY_CUA -> SET (sk-***2222", rendered)
        self.assertNotIn("sk-omni-1111", rendered)
        self.assertNotIn("sk-cua-2222", rendered)

        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", side_effect=AgymrError("missing")), \
             patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
            main(["--key", "sk-example-1234", "--agymr-info"])
        self.assertEqual(exited.exception.code, 0)
        self.assertIn("--key -> SET (sk-***1234", out.getvalue())
        self.assertNotIn("sk-example-1234", out.getvalue())

    def test_check_selects_omni_for_carbon_cua_for_neon_and_honors_cli_key(self) -> None:
        base_env = {
            "MODELROUTER_API_KEY_OMNI": "sk-omni",
            "MODELROUTER_API_KEY_CUA": "sk-cua",
        }
        # Default Carbon check -> OMNI
        with patch.dict(os.environ, base_env, clear=True), \
             patch("agymr.cli.urllib.request.urlopen") as urlopen, \
             patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
            response = urlopen.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"candidates":[{"content":{"parts":[{"text":"OK"}]}}]}'
            main(["--agymr-check"])
        self.assertEqual(exited.exception.code, 0)
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_header("Authorization"), "Bearer sk-omni")
        self.assertIn("(MODELROUTER_API_KEY_OMNI)", out.getvalue())

        # Neon check -> CUA
        with patch.dict(os.environ, {**base_env, "AGYMR_CHECK_MODEL": "gemini-4-neon"}, clear=True), \
             patch("agymr.cli.urllib.request.urlopen") as urlopen, \
             patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
            response = urlopen.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"candidates":[{"content":{"parts":[{"text":"OK"}]}}]}'
            main(["--agymr-check"])
        self.assertEqual(exited.exception.code, 0)
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_header("Authorization"), "Bearer sk-cua")
        self.assertIn("(MODELROUTER_API_KEY_CUA)", out.getvalue())

        # Neon check with --key -> overrides CUA
        with patch.dict(
            os.environ,
            {**base_env, "AGYMR_CHECK_MODEL": "gemini-4-neon", "AGYMR_WIRE_PROTOCOL": "openai"},
            clear=True,
        ), patch("agymr.cli.urllib.request.urlopen") as urlopen, \
             patch("sys.stdout", new_callable=io.StringIO) as out, self.assertRaises(SystemExit) as exited:
            response = urlopen.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"choices":[{"message":{"content":"OK"}}]}'
            main(["--agymr-check", "--key=sk-cli"])
        self.assertEqual(exited.exception.code, 0)
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_header("Authorization"), "Bearer sk-cli")
        self.assertNotIn("sk-cli", out.getvalue())


class TestCarbonAndParity(unittest.TestCase):
    def test_legacy_vertex_selection_is_translated_without_editing_agy_settings(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            settings = Path(home) / ".gemini/antigravity-cli/settings.json"
            settings.parent.mkdir(parents=True)
            env = {"HOME": home, "MODELROUTER_API_KEY_OMNI": "test", "MODELROUTER_API_KEY_CUA": "test"}
            for saved, args, expected in (
                ("vertex_ai.gemini-4-carbon-low", ["--no-server"], "low"),
                ("vertex_ai.gemini-4-carbon-medium", ["-p", "hi"], "medium"),
                ("vertex_ai.gemini-4-carbon-high", ["--effort", "low"], "high"),
                ("vertex_ai.gemini-4-carbon", [], "medium"),
                ("vertex_ai.gemini-4-carbon-low", ["--settings", "{}"], "low"),
                ("Gemini 4 Neon (Low)", ['--settings={"model":"vertex_ai.gemini-4-carbon-high"}'], "high"),
                ("vertex_ai.gemini-4-carbon-low", ["--settings", str(settings)], "low"),
                ("Vertex AI Gemini 4 Carbon (High)", [], None),
                ("Gemini 4 Carbon (Medium)", [], None),
                ("vertex_ai.gemini-4-carbon-low", ["--model=gemini-4-neon"], None),
                ("vertex_ai.gemini-4-carbon-low", ["--settings", '{"model":"Gemini 4 Neon (Low)"}'], None),
                ("vertex_ai.gemini-4-carbon-low", ["-settings=file.json"], None),
            ):
                before = json.dumps({"model": saved, "trustedWorkspaces": [home]})
                settings.write_text(before)
                with self.subTest(saved=saved, args=args), patch.dict(os.environ, env, clear=True), \
                     patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
                     patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
                     self.assertRaises(SystemExit):
                    main(args)
                cmd = launch.call_args.args[0]
                overrides = ["--model", "vertex_ai.gemini-4-carbon", "--effort", expected] if expected else []
                self.assertEqual(cmd, ["/native/agy", *overrides, *args])
                self.assertEqual(settings.read_text(), before)

    def test_neon_only_openai_still_maps_xhigh_without_masking_or_retry(self) -> None:
        env = {"AGYMR_MODELS": "gemini-4-neon", "AGYMR_ACCOUNT_RETRY": "0",
               "AGYMR_REDACT": "0", "AGYMR_WIRE_PROTOCOL": "openai"}
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
             self.assertRaises(SystemExit):
            main(["--key", "test-key", "-p", "hi"])
        self.assertFalse(launch.call_args.kwargs["map_carbon"])

    def test_carbon_launch_preserves_the_selected_provider_prefix(self) -> None:
        model = "gemini-4-carbon"
        router_model = "vertex_ai.gemini-4-carbon"
        neon_override = ["--model", router_model, "--model", "gemini-4-neon-low"]
        cases = (
            ([], [], "hello"),
            (["--model", model], ["--model", model], "hello"),
            (["--model=gemini-4-carbon-low"], ["--model=gemini-4-carbon-low"], "hello"),
            ([f"--model={router_model}"], [f"--model={router_model}"], "hello"),
            (["--model", router_model, "--effort", "medium"], ["--model", router_model, "--effort", "medium"], "hello"),
            (neon_override, neon_override, "hello"),
            (
                ["--model", "gemini-4-neon-low", "--model", router_model],
                ["--model", "gemini-4-neon-low", "--model", router_model],
                "hello",
            ),
            ([], [], f"--model={router_model}"),
        )
        env = {"MODELROUTER_API_KEY_OMNI": "sk-test", "AGYMR_ACCOUNT_RETRY": "0"}
        for args, expected, prompt in cases:
            with self.subTest(args=args, prompt=prompt):
                with patch.dict(os.environ, env, clear=True), \
                     patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
                     patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
                     self.assertRaises(SystemExit) as exited:
                    main([*args, "-p", prompt])
                self.assertEqual(exited.exception.code, 0)
                command, child_env = launch.call_args.args
                self.assertEqual(command, ["/native/agy", *expected, "-p", prompt])
                self.assertEqual(child_env["AGY_LLM_GATEWAY_MODELS"].split(",")[0], f"{model}-high")
                self.assertEqual(child_env["AGYMR_ACCOUNT_RETRY"], "0")
                self.assertTrue(launch.call_args.kwargs["map_carbon"])

    def test_check_preserves_carbon_prefix_while_resolving_effort_suffix(self) -> None:
        for model, expected in (
            ("", "vertex_ai.gemini-4-carbon"),
            ("gemini-4-carbon", "gemini-4-carbon"),
            ("gemini-4-carbon-high", "gemini-4-carbon"),
            ("vertex_ai.gemini-4-carbon", "vertex_ai.gemini-4-carbon"),
            ("vertex_ai.gemini-4-carbon-low", "vertex_ai.gemini-4-carbon"),
        ):
            check_env = {"MODELROUTER_API_KEY_OMNI": "sk-test", "AGYMR_CHECK_MODEL": model}
            with self.subTest(model=model), patch.dict(os.environ, check_env, clear=True), \
                 patch("agymr.cli.urllib.request.urlopen") as urlopen, \
                 patch("sys.stdout", new_callable=io.StringIO) as out, \
                 self.assertRaises(SystemExit) as exited:
                response = urlopen.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = json.dumps({"candidates": [{"content": {"parts": [
                    {"thought": True, "text": "private reasoning"}, {"text": "OK"},
                ]}}]}).encode()
                main(["--agymr-check"])
            self.assertEqual(exited.exception.code, 0)
            request = urlopen.call_args.args[0]
            self.assertEqual(
                request.full_url,
                "https://mr-gateway-pub.alibaba-inc.com/protocol/vertex/v1beta/models/"
                f"{expected}:generateContent",
            )
            self.assertEqual(request.get_header("Authorization"), "Bearer sk-test")
            self.assertEqual(request.get_header("X-goog-api-key"), "sk-test")
            if model.endswith(("-high", "-low")):
                config = json.loads(request.data)["generationConfig"]["thinkingConfig"]
                self.assertEqual(config["thinkingLevel"], model.rsplit("-", 1)[1].upper())
            self.assertIn("reply='OK'", out.getvalue())

    def test_openai_check_uses_the_neon_route_and_xhigh_effort(self):
        env = {"MODELROUTER_API_KEY_CUA": "neon-test", "AGYMR_WIRE_PROTOCOL": "openai",
               "AGYMR_CHECK_MODEL": "gemini-4-neon-xhigh"}
        with patch.dict(os.environ, env, clear=True), patch("agymr.cli.urllib.request.urlopen") as urlopen, \
             patch("sys.stdout", new_callable=io.StringIO), self.assertRaises(SystemExit) as exited:
            response = urlopen.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"choices":[{"message":{"content":"OK"}}]}'
            main(["--agymr-check"])
        self.assertEqual(exited.exception.code, 0)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer neon-test")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "gemini-4-neon")
        self.assertEqual(body["reasoning_effort"], "xhigh")

    def test_local_commands_help_and_unknown_flags_bypass_api_key_lookup(self) -> None:
        no_auth_cases = (
            ["--version"],
            ["--no-server", "--version"],
            ["--model", "gemini-4-carbon", "--version"],
            ["-p", "--agymr-info", "--version"],
            ["--help"],
            ["-h"],
            ["--no-server", "--help"],
            ["-p", "--help"],
            ["models", "--help"],
            ["models", "-h"],
            ["agent", "--help"],
            ["conversations", "list"],
            ["--settings", "{}", "conversations", "list"],
            ["remote-control", "status"],
            ["server", "status"],
            ["plugin", "list"],
            ["mcp", "list"],
            ["-V"],
            ["--bogus-flag"],
            ["not-a-subcommand"],
            ["--no-server", "-p", "--model=vertex_ai.gemini-4-carbon"],
        )
        for args in no_auth_cases:
            with self.subTest(args=args), patch.dict(os.environ, {}, clear=True), \
                 patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
                 patch("agymr.cli._read_shell_api_key") as shell_lookup, \
                 patch("os.execvpe") as execvpe:
                main(args)
                shell_lookup.assert_not_called()
                execvpe.assert_called_once()
                self.assertEqual(execvpe.call_args.args[1], ["/native/agy", *args])

    def test_neon_uses_masking_proxy_with_retries_disabled(self) -> None:
        env = {"AGYMR_MODELS": "gemini-4-neon-high", "AGYMR_ACCOUNT_RETRY": "0"}
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
             self.assertRaises(SystemExit) as exited:
            main(["--key", "test-key", "-p", "hi"])
        self.assertEqual(exited.exception.code, 0)
        launch.assert_called_once()
        self.assertFalse(launch.call_args.kwargs["map_carbon"])

    def test_image_exclusion_alone_requires_proxy(self) -> None:
        env = {"AGYMR_MODELS": "gemini-4-neon-high", "AGYMR_ACCOUNT_RETRY": "0",
               "AGYMR_REDACT": "0", "AGYMR_OMIT_IMAGE_SHA256": "0" * 64}
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("agymr.cli.launch_with_retry", return_value=0) as launch, \
             patch("os.execvpe") as execvpe, self.assertRaises(SystemExit) as exited:
            main(["--key", "test-key", "-p", "hi"])
        self.assertEqual(exited.exception.code, 0)
        launch.assert_called_once()
        execvpe.assert_not_called()

    def test_neon_execs_directly_with_one_key_and_retries_and_masking_disabled(self) -> None:
        env = {"AGYMR_MODELS": "gemini-4-neon-high", "AGYMR_ACCOUNT_RETRY": "0", "AGYMR_REDACT": "0"}
        with patch.dict(os.environ, env, clear=True), \
             patch("agymr.cli.resolve_agy_binary", return_value="/native/agy"), \
             patch("agymr.cli.launch_with_retry") as launch, \
             patch("os.execvpe") as execvpe:
            main(["--key", "test-key", "-p", "hi"])
        launch.assert_not_called()
        execvpe.assert_called_once()
        _, cmd, child_env = execvpe.call_args.args
        self.assertEqual(cmd, ["/native/agy", "-p", "hi"])
        self.assertEqual(child_env["AGY_LLM_GATEWAY_URL"], DEFAULT_VERTEX_BASE_URL)
        self.assertEqual(child_env["AGY_LLM_GATEWAY_MODELS"], "gemini-4-neon-high")
        self.assertEqual(child_env["AGY_LLM_GATEWAY_API_KEY"], "test-key")


if __name__ == "__main__":
    unittest.main()
