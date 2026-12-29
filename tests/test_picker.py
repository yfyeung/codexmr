"""Exercise the native menu in an isolated tmux session with a local-only gateway."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from agymr import cli


@unittest.skipUnless(os.environ.get("AGYMR_TEST_TUI") == "1", "set AGYMR_TEST_TUI=1 with agy and tmux installed")
class TestNativePicker(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(shutil.which("tmux"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        config = self.home / ".gemini/antigravity-cli"
        (config / "cache").mkdir(parents=True)
        (config / "cache/onboarding.json").write_text(json.dumps({
            "consumerOnboardingComplete": True, "enterpriseOnboardingComplete": True,
            "onboardingComplete": True,
        }))
        (config / "telemetry_force_disabled").touch()
        self.settings = config / "settings.json"
        self.settings.write_text(json.dumps({"trustedWorkspaces": [str(self.home)]}))
        self.env = {
            "HOME": str(self.home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8",
            "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]),
            "AGYMR_AGY_BIN": str(cli.resolve_agy_binary()), "AGYMR_GUARD": "0",
            "AGYMR_BASE_URL": "http://127.0.0.1:9",
        }
        self.addCleanup(self.tmux, "kill-server", check=False)

    def tmux(self, *args, check=True):
        return subprocess.run(
            ["tmux", "-f", "/dev/null", "-S", str(self.home / "mux"), *args],
            env=self.env, cwd=self.home, capture_output=True, text=True, check=check, timeout=10,
        ).stdout

    def wait_for(self, *texts):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            screen = self.tmux("capture-pane", "-p")
            if all(text in screen for text in texts):
                return screen
            time.sleep(0.08)
        self.fail(f"Missing {texts!r} in terminal\n{screen}")

    def launch(self, protocol, width):
        self.env["AGYMR_WIRE_PROTOCOL"] = protocol
        self.tmux("new-session", "-d", "-x", str(width), "-y", "34",
                  sys.executable, "-m", "agymr", "--key", "test", "--no-server")
        self.wait_for("for shortcuts")

    def menu(self):
        self.tmux("send-keys", "-l", "/model")
        self.wait_for("Set a model")
        self.tmux("send-keys", "Enter")
        screen = self.wait_for("Switch Model", "Effort", "(current)")
        menu = screen.split("Switch Model")[-1].partition("Effort")[0]
        self.assertNotIn("vertex_ai.", menu)
        self.assertEqual(menu.count("(current)"), 1)
        rows = [line.lstrip("> ").partition(" (current)")[0].strip() for line in menu.splitlines()
                if "Gemini" in line]
        self.assertEqual(rows, ["Gemini 4 Carbon", "Vertex AI Gemini 4 Carbon", "Gemini 4 Neon"])

    def test_navigation_cancel_search_and_restart(self):
        self.launch("vertex", 115)
        self.wait_for("Gemini 4 Carbon · high")
        self.menu()
        self.tmux("send-keys", "Left", "Escape")
        self.wait_for("Exited /model", "Gemini 4 Carbon · high")
        self.assertNotIn("model", json.loads(self.settings.read_text()))
        self.menu()
        self.tmux("send-keys", "Down")
        self.wait_for("> Vertex AI Gemini 4 Carbon")
        self.tmux("send-keys", "Left", "Enter")
        self.wait_for("Model set to Vertex AI Gemini 4 Carbon (Low)", "Vertex AI Gemini 4 Carbon · low")
        self.assertEqual(json.loads(self.settings.read_text())["model"], "Vertex AI Gemini 4 Carbon (Low)")
        self.tmux("kill-server")
        self.launch("openai", 80)
        self.wait_for("Vertex AI Gemini 4 Carbon · low")
        self.menu()
        self.tmux("send-keys", "-l", "Neon")
        self.wait_for("> Gemini 4 Neon", "xhigh")
        self.tmux("send-keys", "Right", "Right", "Enter")
        self.wait_for("Model set to Gemini 4 Neon (XHigh)", "Gemini 4 Neon · xhigh")
        self.assertEqual(json.loads(self.settings.read_text())["model"], "Gemini 4 Neon (XHigh)")
