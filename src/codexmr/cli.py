"""codexmr and codexmr-ctl console entry points."""
import argparse
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

from . import state
from .catalog import global_codex, refresh
from .process import client_env, run_client
from .retry import retry_proxy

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


def session_catalog(binary, cfg):
    state.start(cfg)
    return refresh(binary, cfg.gateway_url, cfg.catalog_path, local_key())


def local_key():
    return os.environ.get("MAGPIE_CODEXMR_KEY", "magpie-codex")


def launch(args):
    binary = global_codex(state.default_prefix())
    (command, sub), flags = inspect_args(args)
    env = client_env(state.default_prefix())
    if (command in ADMIN or (command == "debug" and sub not in {"models", "prompt-input"})
            or (command == "app-server" and sub in {"daemon", "proxy", "generate-ts", "generate-json-schema"})
            or {"-h", "--help", "-V", "--version"} & flags
            or (command == "debug" and sub == "models" and "--bundled" in flags)):
        return run_client([binary, *args], env)

    cfg = state.load()
    catalog = session_catalog(binary, cfg)
    if command == "debug" and sub == "models":
        return run_client([binary, "-c", "model_catalog_json=" + json.dumps(str(cfg.catalog_path)), *args], env)
    env["CODEX_HOME"] = str(cfg.profile_path.parent)
    env["MAGPIE_CODEXMR_KEY"] = local_key()
    if command == "app-server":
        return run_app_server(binary, cfg, args, env, catalog)
    with retry_proxy(cfg.gateway_url, catalog=catalog) as endpoint:
        overrides = {"model_providers.magpie_mr.base_url": endpoint,
                     "model_providers.magpie_mr.model_catalog_url": endpoint + "/codex/models",
                     "model_providers.magpie_mr.supports_websockets": False,
                     "model_catalog_json": str(cfg.catalog_path)}
        cmd = [binary, "--no-daemon"]
        if not ({"--profile", "-p"} & flags):
            cmd += ["--profile", cfg.profile_path.name.removesuffix(".config.toml")]
        for field, value in overrides.items():
            cmd += ["-c", field + "=" + json.dumps(value)]
        return run_client(cmd + args, env)


def run_app_server(binary, cfg, args, env, catalog):
    # app-server accepts config overrides but the CLI rejects --profile here.
    profile = tomllib.loads(cfg.profile_path.read_text())
    with retry_proxy(cfg.gateway_url, catalog=catalog) as endpoint:
        profile["model_catalog_json"] = str(cfg.catalog_path)
        provider = profile["model_providers"]["magpie_mr"]
        provider.update(base_url=endpoint, model_catalog_url=endpoint + "/codex/models",
                        supports_websockets=False)

        args_override = []
        for key, value in profile.items():
            args_override.extend(["-c", key + "=" + toml_value(value)])
        return run_client([binary, *args_override, *args], env)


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


def run_control(args):
    parser = argparse.ArgumentParser(prog="codexmr-ctl", description="管理 codexmr 网关和模型")
    sub = parser.add_subparsers(dest="action", required=True)
    init = sub.add_parser("init", help="初始化配置")
    init.add_argument("--key-file", type=Path)
    init.add_argument("--upstream-url")
    init.add_argument("--gateway-port", type=int, default=3425)
    init.add_argument("--web-port", type=int, default=3430)
    sub.add_parser("start", help="启动网关")
    sub.add_parser("stop", help="停止网关")
    sub.add_parser("status", help="查看网关状态")
    sub.add_parser("sync", help="同步模型目录和推理档位")
    key = sub.add_parser("set-key", help="更新 ModelRouter 密钥")
    key.add_argument("--key-file", type=Path)
    check = sub.add_parser("check", help="检查网关、模型和滤网")
    check.add_argument("--all-words", action="store_true")
    check.add_argument("--online", action="store_true")
    options = parser.parse_args(args)
    if options.action == "init":
        cfg = state.load(key_file=options.key_file, upstream_url=options.upstream_url,
                         gateway_port=options.gateway_port, web_port=options.web_port)
        print("配置目录", cfg.root)
        return 0
    cfg = state.load()
    if options.action == "start":
        print("Magpie", state.start(cfg)["version"])
    elif options.action == "stop":
        state.stop(cfg)
        print("网关已停止")
    elif options.action == "status":
        info = state.status(cfg)
        print(f"Magpie {info['version']}，PID {info['pid']}" if info else "网关已停止")
    elif options.action == "set-key":
        state.set_key(cfg, options.key_file)
        print("ModelRouter 密钥已更新")
    else:
        binary = global_codex(cfg.root)
        catalog = session_catalog(binary, cfg)
        print(f"已同步 {len(catalog['models'])} 个模型及推理档位", flush=True)
        if options.action == "check":
            from .checks import check_installation
            check_installation(cfg, options, catalog)
    return 0


def entry(function):
    try:
        return function(sys.argv[1:])
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"codexmr: {exc}", file=sys.stderr)
        return 1


def main():
    return entry(launch)


def control():
    return entry(run_control)
