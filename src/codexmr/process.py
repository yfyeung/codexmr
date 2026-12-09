"""Pass the terminal and normal process exit status through to global Codex."""
import os
from pathlib import Path
import signal
import subprocess


def client_env(prefix):
    env = os.environ.copy()
    # A shell opened by the old codexmr can still contain its bundled ripgrep.
    private = (prefix / "payload/codex").resolve()
    env["PATH"] = os.pathsep.join(path for path in os.get_exec_path()
                                  if not Path(path).resolve().is_relative_to(private))
    env.pop("CODEX_MANAGED_PACKAGE_ROOT", None)
    for key in list(env):
        if key.startswith("CODEX_MANAGED_BY_"):
            env.pop(key)
    return env


def run_client(command, env):
    child = None
    pending = []
    forwarded = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)

    def forward(signum, _frame):
        if child is None:
            pending.append(signum)
        elif child.poll() is None:
            child.send_signal(signum)

    old = {sig: signal.signal(sig, forward) for sig in forwarded}
    try:
        child = subprocess.Popen(command, env=env)
        for sig in pending:
            child.send_signal(sig)
        result = child.wait()
        return result if result >= 0 else 128 - result
    finally:
        for sig, previous in old.items():
            signal.signal(sig, previous)
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait()
