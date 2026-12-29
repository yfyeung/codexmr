"""Launch Codex with ModelRouter session options."""
from contextlib import contextmanager, nullcontext
import datetime
import json
import os
import secrets
import signal
import subprocess
import sys
import tomllib

from . import state, filter as local_filter
from .responses import Responses
from .catalog import global_codex, refresh
from .process import client_env, run_client
from .retry import retry_log_path, retry_proxy

ADMIN = {"agents", "login", "logout", "completion", "update", "doctor", "features", "help",
         "exec-server", "remote-control", "plugin", "migrate-rollouts"}
VALUE_OPTIONS = {"-c", "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env",
                 "--env", "-i", "--image", "-m", "--model", "--local-provider", "-p", "--profile",
                 "-s", "--sandbox", "-C", "--cd", "--add-dir", "-a", "--ask-for-approval"}


def inspect_args(args):
    """Find the command and option names, respecting option values and --."""
    names = []
    flags = set()
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            break
        if token.startswith("-"):
            name = token.split("=", 1)[0]
            if len(name) > 2 and name[:2] in VALUE_OPTIONS and not name.startswith("--"):
                name = name[:2]
            flags.add(name)
            if token in VALUE_OPTIONS:
                next(tokens, None)
        elif not names or (len(names) == 1 and names[0] in {"debug", "app-server"}):
            names.append(token)
    return (names + [None, None])[:2], flags


def extract_key(args):
    """Consume only the wrapper's option. Everything after -- belongs to Codex."""
    key = None
    forwarded = []
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            forwarded.extend([token, *tokens])
            break
        if token == "--key" or token.startswith("--key="):
            if key is not None:
                raise ValueError("--key 只能指定一次")
            key = next(tokens, "") if token == "--key" else token.partition("=")[2]
            if not key or key.startswith("-") or any(c.isspace() for c in key):
                raise ValueError("--key 需要一个非空且不含空白字符的 ModelRouter 密钥")
        else:
            forwarded.append(token)
    return key, forwarded


def local_key():
    return os.environ.get("MAGPIE_CODEXMR_KEY") or secrets.token_urlsafe(32)


@contextmanager
def session_proxy(cfg, catalog, *, token=None, **timing):
    timing.setdefault('retry_log', retry_log_path(os.environ))
    enabled = cfg.settings.get("redact", True)
    with local_filter.Engine(cfg.root, cfg.settings) if enabled else nullcontext() as engine:
        relay = Responses(cfg.provider, token or local_key(), engine)
        with retry_proxy(cfg.provider["responses"], catalog=catalog, relay=relay, **timing) as url:
            yield url


def launch(args):
    key, args = extract_key(args)
    if args[:1] == ["--codexmr-check-filter"]:
        if len(args) > 2:
            raise ValueError("用法: codexmr --codexmr-check-filter [FILE.xlsx]")
        if not local_filter.check(state.default_prefix(), *args[1:]):
            raise RuntimeError("本地滤网校验失败")
        return 0
    binary = global_codex(state.default_prefix())
    (command, sub), flags = inspect_args(args)
    env = client_env(state.default_prefix())
    env.pop("MODELROUTER_API_KEY", None)
    if command is None and {"-h", "--help"} & flags:
        print("codexmr [--key <MR_KEY>] [Codex 参数]\n  --key  仅本次使用指定的 ModelRouter 密钥\n"
              "  --codexmr-check-filter [FILE.xlsx]  离线检查内置词表或指定登记表\n", flush=True)
    if (command in ADMIN or (command == "debug" and sub not in {"models", "prompt-input"})
            or (command == "app-server" and sub in {"daemon", "proxy", "generate-ts", "generate-json-schema"})
            or {"-h", "--help", "-V", "--version"} & flags
            or (command == "debug" and sub == "models" and "--bundled" in flags)):
        return run_client([binary, *args], env)

    with state.session(key) as cfg:
        # A private first run skips the normal profile write that creates CODEX_HOME.
        cfg.profile_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        env["CODEX_HOME"] = str(cfg.profile_path.parent)
        catalog = refresh(binary, cfg.provider, cfg.catalog_path)
        if command == "debug" and sub == "models":
            override = "model_catalog_json=" + json.dumps(str(cfg.catalog_path))
            return run_client([binary, "-c", override, *args], env)
        env["MAGPIE_CODEXMR_KEY"] = local_key()
        with session_proxy(cfg, catalog, token=env["MAGPIE_CODEXMR_KEY"]) as endpoint:
            cmd = client_command(binary, cfg, endpoint, command, flags)
            return run_client(cmd + args, env)


def client_command(binary, cfg, endpoint, command, flags):
    cmd = [binary] if command == "app-server" else [binary, "--no-daemon"]
    custom_profile = bool({"--profile", "-p"} & flags)
    provider = dict(base_url=endpoint, model_catalog_url=endpoint + "/codex/models",
                    supports_websockets=False)
    # app-server rejects --profile. A first run with --key has no profile on disk.
    has_profile = cfg.profile_path.is_file()
    if command == "app-server" or (not custom_profile and not has_profile):
        profile = cfg.profile_path.read_text() if has_profile else state.profile(cfg).decode()
        overrides = tomllib.loads(profile)
        overrides["model_providers"]["magpie_mr"].update(provider)
    else:
        if not custom_profile:
            cmd += ["--profile", cfg.profile_path.name.removesuffix(".config.toml")]
        overrides = {"model_providers.magpie_mr." + k: v for k, v in provider.items()}
    overrides["model_catalog_json"] = str(cfg.catalog_path)
    for field, value in overrides.items():
        cmd += ["-c", field + "=" + toml_value(value)]
    return cmd


def toml_value(value):
    """Encode one complete TOML value so nested map keys retain literal dots."""
    if isinstance(value, dict):
        pairs = (json.dumps(k, ensure_ascii=False) + "=" + toml_value(v) for k, v in value.items())
        return "{" + ",".join(pairs) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(toml_value, value)) + "]"
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return json.dumps(value, ensure_ascii=False)


def main():
    # run_client forwards signals while Codex is running. During startup, unwind
    # the session context as well so a cancelled launch leaves no worker process.
    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
                if signal.getsignal(sig) == signal.SIG_DFL}
    try:
        return launch(sys.argv[1:])
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"codexmr: {exc}", file=sys.stderr)
        return 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
