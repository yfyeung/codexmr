"""Version-decoupled Antigravity CLI (`agy`) launcher backed by ModelRouter.

`agymr` never bundles or pins an `agy` binary. On every invocation it resolves
the locally installed `agy` binary (following symlinks and bypassing wrapper
scripts such as Idealab launchers) and configures its ModelRouter gateway.
Carbon uses `MODELROUTER_API_KEY_OMNI` and Neon uses `MODELROUTER_API_KEY_CUA`
by default. An explicit `--key` applies to all models in the session.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence
from urllib.parse import quote, urlsplit, urlunsplit

from . import __version__, magpie, masking, rules
from .retry import (
    AGY_CARBON_MODEL,
    AGY_CARBON_TIERS,
    AGY_NEON_MODEL,
    AGY_NEON_TIERS,
    CARBON_API_KEY_ENV,
    CARBON_MODEL,
    DEFAULT_ATTEMPT_TIMEOUT,
    NEON_API_KEY_ENV,
    VERTEX_CARBON_NAMES,
    VERTEX_CARBON_TIERS,
    attempt_timeout,
    is_carbon_model,
    is_neon_model,
    launch_with_retry,
    retry_interval,
    retry_log_path,
)

DEFAULT_VERTEX_BASE_URL = "https://mr-gateway-pub.alibaba-inc.com/protocol/vertex"
DEFAULT_OPENAI_BASE_URL = "https://mr-gateway-pub.alibaba-inc.com/protocol/openai"
DEFAULT_BASE_URL = DEFAULT_VERTEX_BASE_URL
DEFAULT_API_KEY_ENV = "MODELROUTER_API_KEY"
VERTEX_WIRE_PROTOCOL = "vertex"
OPENAI_WIRE_PROTOCOL = "openai"
DEFAULT_WIRE_PROTOCOL = VERTEX_WIRE_PROTOCOL

CARBON_MODELS = ",".join((*AGY_CARBON_TIERS, *VERTEX_CARBON_TIERS))
NEON_MODELS = ",".join(AGY_NEON_TIERS)
DEFAULT_MODELS = f"{CARBON_MODELS},{NEON_MODELS}"
DEFAULT_CHECK_MODEL = CARBON_MODEL

# Known `agy` top-level flags that consume the next argv token when passed without `=`.
_AGY_VALUE_FLAGS = frozenset(
    {
        "--add-dir", "-add-dir",
        "--agent", "-agent",
        "--conversation", "-conversation", "-r", "--r",
        "--effort", "-effort",
        "--hub-port", "-hub-port",
        "-i", "--i",
        "--input-format", "-input-format",
        "--json-schema", "-json-schema",
        "--log-file", "-log-file",
        "--mode", "-mode",
        "--model", "-model",
        "--output-format", "-output-format",
        "-p", "--p",
        "--print", "-print",
        "--print-timeout", "-print-timeout",
        "--project", "-project",
        "--prompt", "-prompt",
        "--prompt-interactive", "-prompt-interactive",
        "--resume", "-resume",
        "--settings", "-settings",
    }
)

# Known `agy` top-level boolean flags (consume no separate value token).
_AGY_BOOL_FLAGS = frozenset(
    {
        "-c", "--c",
        "--continue", "-continue",
        "--dangerously-skip-permissions", "-dangerously-skip-permissions",
        "--disable-slash-commands", "-disable-slash-commands",
        "--hub", "-hub",
        "--new-project", "-new-project",
        "--no-server", "-no-server",
        "--remote-agent", "-remote-agent",
        "--remote-control", "-remote-control",
        "--sandbox", "-sandbox",
        "--server", "-server",
        "--version", "-version",
        "--help", "-help", "-h", "--h",
    }
)

_AGY_PROMPT_FLAGS = frozenset(
    {
        "-p", "--p",
        "--print", "-print",
        "--prompt", "-prompt",
        "-i", "--i",
        "--prompt-interactive", "-prompt-interactive",
    }
)
_AGY_KNOWN_TOP_FLAGS = _AGY_VALUE_FLAGS | _AGY_BOOL_FLAGS

# Known `agy` subcommands that operate purely locally and never require gateway credentials.
PASSTHROUGH_NO_AUTH_SUBCOMMANDS = frozenset(
    {
        "changelog",
        "conversations",
        "help",
        "install",
        "login",
        "logout",
        "mcp",
        "mic-serve",
        "plugin",
        "plugins",
        "remote-control",
        "server",
        "update",
    }
)

# Known `agy` subcommands that read gateway configuration (unless invoked with `-h`/`--help`).
_GATEWAY_SUBCOMMANDS = frozenset({"acp", "agent", "agents", "agentview", "models", "usage"})

_GO_BOOL_TRUE_VALUES = frozenset({"1", "t", "true"})
_GO_BOOL_FALSE_VALUES = frozenset({"0", "f", "false"})

# Magic headers for native executables (ELF, Mach-O, Universal Mach-O, PE).
_NATIVE_MAGICS = (
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"MZ",
)

_MODELROUTER_HOST_RE = re.compile(
    r"^(?:mr-gateway(?:-[a-z0-9-]+)?|routify(?:-[a-z0-9-]+)?)\.alibaba-inc\.com$",
    re.IGNORECASE,
)

# Patterns commonly used by shell wrappers (e.g. launch-agy) to reference the real binary.
_WRAPPER_BINARY_PATTERNS = (
    re.compile(r"""^\s*binary\s*=\s*["']([^"'\n]+)["']""", re.MULTILINE),
    re.compile(r"""^\s*binary\s*=\s*([^\s#;]+)""", re.MULTILINE),
    re.compile(r"""\bexec\s+["']([^"'\n]*?/agy)["']"""),
    re.compile(r"""["']((?:\$HOME|\$\{HOME\}|~|/)[^"'\n]*?/agy)["']"""),
)


class AgymrError(RuntimeError):
    """User-facing error raised by `agymr`."""


@dataclass(frozen=True)
class _ParsedInvocation:
    args: List[str]
    cli_key: Optional[str]
    selected_model: Optional[str]
    special_cmd: Optional[str]
    needs_auth: bool
    settings: Optional[str]
    allow_unauthenticated_fallback: bool = False


def _validate_cli_key(value: str) -> str:
    if not value.strip() or "\n" in value or "\r" in value:
        raise AgymrError("--key requires a non-empty, single-line API key.")
    return value


def _validate_env_key(var_name: str, key: str) -> tuple[str, str]:
    if "\n" in key or "\r" in key:
        raise AgymrError(f"Environment variable {var_name} contains invalid newline characters.")
    return var_name, key


def _subcommand_requests_help(sub_args: Sequence[str]) -> bool:
    for token in sub_args:
        if token == "--":
            break
        if token in ("-h", "--h", "-help", "--help"):
            return True
    return False


def _parse_cli_invocation(
    argv: Sequence[str],
) -> _ParsedInvocation:
    """Parse `agymr`-specific flags while strictly respecting `agy`'s Go flag grammar."""
    tokens = list(argv)
    cleaned: List[str] = []
    selected_model = None
    settings = None

    cli_key: Optional[str] = None
    special_cmd: Optional[str] = None
    help_requested = False
    version_enabled = False
    has_unknown_flag = False
    subcommand: Optional[str] = None
    subcommand_args: List[str] = []

    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]

        if tok == "--":
            rest = tokens[i + 1 :]
            if rest in (["--help"], ["-h"], ["-help"]):
                help_requested = True
            cleaned.extend(tokens[i:])
            if rest and not rest[0].startswith("-"):
                subcommand = rest[0]
                subcommand_args = rest[1:]
            elif rest:
                has_unknown_flag = True
            break

        if not tok.startswith("-") or tok == "-":
            subcommand = tok
            subcommand_args = tokens[i + 1 :]
            cleaned.extend(tokens[i:])
            break

        # Wrapper-only diagnostics.
        if tok in ("--agymr-help", "--agymr-info", "--agymr-check", "--agymr-check-filter"):
            if special_cmd is None:
                special_cmd = tok
            i += 1
            continue

        # Wrapper-only `--key` option.
        if tok == "--key":
            if i + 1 >= n:
                raise AgymrError("--key requires a non-empty, single-line API key.")
            next_val = tokens[i + 1]
            if next_val.startswith("-"):
                raise AgymrError("--key requires a non-empty, single-line API key.")
            cli_key = _validate_cli_key(next_val)
            i += 2
            continue
        if tok.startswith("--key="):
            cli_key = _validate_cli_key(tok.partition("=")[2])
            i += 1
            continue

        name, sep, inline_val = tok.partition("=")

        if name in ("-h", "--h", "-help", "--help"):
            help_requested = True
            cleaned.append(tok)
            i += 1
            continue

        if name in ("--version", "-version"):
            if not sep:
                version_enabled = True
            else:
                lowered = inline_val.strip().lower()
                if lowered in _GO_BOOL_TRUE_VALUES:
                    version_enabled = True
                elif lowered in _GO_BOOL_FALSE_VALUES:
                    version_enabled = False
                else:
                    has_unknown_flag = True
            cleaned.append(tok)
            i += 1
            continue

        if name in _AGY_BOOL_FLAGS:
            if sep and inline_val.strip().lower() not in (_GO_BOOL_TRUE_VALUES | _GO_BOOL_FALSE_VALUES):
                has_unknown_flag = True
            cleaned.append(tok)
            i += 1
            continue

        if name in _AGY_VALUE_FLAGS:
            cleaned.append(tok)
            i += 1
            value = inline_val
            if not sep:
                if i >= n:
                    has_unknown_flag = True
                    continue
                value = tokens[i]
                cleaned.append(value)
                i += 1
                if value in ("-h", "--h", "-help", "--help"):
                    help_requested = True
                elif value == "--" and i < n and tokens[i] in ("-h", "--h", "-help", "--help"):
                    help_requested = True
                elif name in _AGY_PROMPT_FLAGS and value.partition("=")[0] in _AGY_KNOWN_TOP_FLAGS:
                    has_unknown_flag = True
            if name in ("--settings", "-settings"):
                settings = value
            elif name in ("--model", "-model"):
                selected_model = value
            continue

        has_unknown_flag = True
        cleaned.append(tok)
        i += 1

    if special_cmd is not None:
        needs_auth = special_cmd == "--agymr-check"
        allow_unauthenticated_fallback = False
    elif help_requested or version_enabled:
        needs_auth = False
        allow_unauthenticated_fallback = False
    elif subcommand is not None and subcommand in PASSTHROUGH_NO_AUTH_SUBCOMMANDS:
        needs_auth = False
        allow_unauthenticated_fallback = False
    elif subcommand is not None and subcommand in _GATEWAY_SUBCOMMANDS:
        needs_auth = not _subcommand_requests_help(subcommand_args)
        allow_unauthenticated_fallback = has_unknown_flag
    elif has_unknown_flag or subcommand is not None:
        needs_auth = True
        allow_unauthenticated_fallback = True
    else:
        needs_auth = True
        allow_unauthenticated_fallback = False

    return _ParsedInvocation(
        args=cleaned,
        cli_key=cli_key,
        selected_model=selected_model,
        special_cmd=special_cmd,
        needs_auth=needs_auth,
        settings=settings,
        allow_unauthenticated_fallback=allow_unauthenticated_fallback,
    )


def is_executable_file(path: Path) -> bool:
    """Return True if `path` resolves to an existing, executable regular file."""
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def is_native_binary(path: Path) -> bool:
    """Return True if `path` starts with a native executable magic header."""
    if not is_executable_file(path):
        return False
    try:
        with path.open("rb") as fh:
            header = fh.read(4)
    except OSError:
        return False
    return any(header.startswith(magic) for magic in _NATIVE_MAGICS)


def is_shebang_script(path: Path) -> bool:
    """Return True if `path` begins with `#!`."""
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


def _candidate_homes(env: Dict[str, str]) -> List[Path]:
    homes: List[Path] = []
    env_home = env.get("HOME", "").strip()
    if env_home:
        homes.append(Path(env_home))
    if "HOME" not in env:
        homes.append(Path.home())
    else:
        try:
            real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
            if real_home not in homes:
                homes.append(real_home)
        except (KeyError, AttributeError, OSError):
            pass
    return homes


def _expand_shell_path(raw: str, env: Dict[str, str], *, home_override: Optional[Path] = None) -> Path:
    home = str(home_override) if home_override is not None else (env.get("HOME") or str(Path.home()))
    expanded = raw.replace("${HOME}", home).replace("$HOME", home)
    if expanded.startswith("~/"):
        expanded = os.path.join(home, expanded[2:])
    elif expanded == "~":
        expanded = home
    return Path(expanded)


def _extract_wrapped_agy_targets(script_path: Path, env: Dict[str, str]) -> List[Path]:
    """Extract candidate `agy` binary paths referenced inside a shell wrapper script."""
    try:
        content = script_path.read_bytes()[:8192].decode("utf-8", errors="ignore")
    except OSError:
        return []

    seen = set()
    targets: List[Path] = []
    homes = _candidate_homes(env)
    try:
        resolved_script = script_path.resolve()
        for parent in resolved_script.parents:
            if (parent / ".local" / "opt" / "google-antigravity").exists() and parent not in homes:
                homes.append(parent)
                break
    except OSError:
        pass

    for home_dir in homes:
        for pattern in _WRAPPER_BINARY_PATTERNS:
            for match in pattern.finditer(content):
                raw = match.group(1).strip()
                if not raw or "$" in raw.replace("${HOME}", "").replace("$HOME", ""):
                    continue
                candidate = _expand_shell_path(raw, env, home_override=home_dir)
                key = str(candidate)
                if key not in seen:
                    seen.add(key)
                    targets.append(candidate)
    return targets


def _iter_path_candidates(name: str, env: Dict[str, str]) -> Iterable[Path]:
    path_env = env.get("PATH", "")
    seen = set()
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / name
        if not is_executable_file(candidate):
            continue
        resolved = str(candidate.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        yield candidate


def _default_install_candidates(env: Dict[str, str]) -> List[Path]:
    home = Path(env.get("HOME") or str(Path.home()))
    return [
        home / ".local" / "opt" / "google-antigravity" / "current" / "agy",
        home / ".antigravity" / "bin" / "agy",
        home / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/opt/google-antigravity/current/agy"),
    ]


def _is_self_executable(path: Path) -> bool:
    """Avoid resolving back to `agymr` itself."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if resolved.name == "agymr":
        return True
    try:
        if sys.argv and sys.argv[0]:
            if resolved == Path(sys.argv[0]).resolve():
                return True
    except OSError:
        pass
    return False


def resolve_agy_binary(env: Optional[Dict[str, str]] = None) -> Path:
    """Dynamically locate the local Antigravity CLI (`agy`) binary."""
    env_map = dict(os.environ if env is None else env)

    explicit = env_map.get("AGYMR_AGY_BIN", "").strip()
    if explicit:
        explicit_path = _expand_shell_path(explicit, env_map)
        if not is_executable_file(explicit_path):
            raise AgymrError(
                f"AGYMR_AGY_BIN points to a non-executable or missing file: {explicit_path}"
            )
        return explicit_path

    fallback_non_native: Optional[Path] = None

    for candidate in _iter_path_candidates("agy", env_map):
        if _is_self_executable(candidate):
            continue
        if is_native_binary(candidate):
            return candidate
        if is_shebang_script(candidate):
            for wrapped in _extract_wrapped_agy_targets(candidate, env_map):
                if _is_self_executable(wrapped):
                    continue
                if is_native_binary(wrapped):
                    return wrapped
        elif fallback_non_native is None:
            fallback_non_native = candidate

    for candidate in _default_install_candidates(env_map):
        if _is_self_executable(candidate):
            continue
        if is_native_binary(candidate):
            return candidate
        if fallback_non_native is None and is_executable_file(candidate) and not is_shebang_script(candidate):
            fallback_non_native = candidate

    if fallback_non_native is not None:
        return fallback_non_native

    raise AgymrError(
        "Could not locate a local `agy` binary. Install Antigravity CLI (`agy`) "
        "or set AGYMR_AGY_BIN=/path/to/agy."
    )


def normalize_gateway_url(raw_url: str, *, default_protocol: str = DEFAULT_WIRE_PROTOCOL) -> str:
    """Normalize a Vertex or OpenAI-compatible gateway base URL for `agy`."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise AgymrError("Gateway base URL cannot be empty.")

    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise AgymrError(f"Invalid gateway base URL (expected http/https URL): {raw_url!r}")

    path = parts.path.rstrip("/")
    for suffix in ("/v1/chat/completions", "/chat/completions", "/v1beta", "/v1"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break

    hostname = parts.hostname or ""
    if not path and _MODELROUTER_HOST_RE.match(hostname):
        path = f"/protocol/{default_protocol}"

    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _preferred_env_for_model(model: Optional[str]) -> Optional[str]:
    if is_carbon_model(model):
        return CARBON_API_KEY_ENV
    if is_neon_model(model):
        return NEON_API_KEY_ENV
    return None


def _select_api_key(
    env: Dict[str, str],
    override: str,
    *,
    preferred_env: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    if override:
        return (override, env[override]) if env.get(override) else None
    if preferred_env and env.get(preferred_env):
        return preferred_env, env[preferred_env]
    for name in (CARBON_API_KEY_ENV, DEFAULT_API_KEY_ENV, NEON_API_KEY_ENV):
        if env.get(name):
            return name, env[name]
    matches = (name for name, value in env.items() if name.startswith(DEFAULT_API_KEY_ENV) and value)
    name = min(matches, default=None)
    return (name, env[name]) if name is not None else None


def _collect_shell_api_keys(env: Dict[str, str], override: str) -> Dict[str, str]:
    """Read matching variables after Bash or Zsh has loaded its startup files."""
    if override and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", override):
        return {}

    shell_candidates: List[str] = []
    user_shell = env.get("SHELL", "")
    if user_shell and Path(user_shell).name in ("bash", "zsh") and os.access(user_shell, os.X_OK):
        shell_candidates.append(user_shell)
    bash_path = shutil.which("bash") or "/bin/bash"
    if bash_path not in shell_candidates and os.access(bash_path, os.X_OK):
        shell_candidates.append(bash_path)

    for shell_bin in shell_candidates:
        if override:
            query = f'''printf '%s\\0%s\\0' '{override}' "${{{override}:-}}"'''
        elif Path(shell_bin).name == "zsh":
            query = f"""for n in ${{(k)parameters[(I){DEFAULT_API_KEY_ENV}*]}}; do
                printf '%s\\0%s\\0' "$n" "${{(P)n}}"
            done"""
        else:
            query = f"""for n in "${{!{DEFAULT_API_KEY_ENV}@}}"; do
                printf '%s\\0%s\\0' "$n" "${{!n}}"
            done"""
        for mode in ("-ic", "-lic"):
            # A private fd keeps startup banners out of the key data.
            with tempfile.TemporaryFile() as result:
                fd = result.fileno()
                try:
                    subprocess.run(
                        [shell_bin, mode, "{ " + query + f"\n}} >&{fd}"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        env=env, pass_fds=(fd,), timeout=3, check=True,
                    )
                except (OSError, subprocess.SubprocessError):
                    continue
                result.seek(0)
                fields = os.fsdecode(result.read()).split("\0")
            collected = {
                k: v for k, v in zip(fields[::2], fields[1::2]) if k and v
            }
            if collected:
                return collected
    return {}


def _read_shell_api_key(
    env: Dict[str, str],
    override: str,
    *,
    preferred_env: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    collected = _collect_shell_api_keys(env, override)
    if not collected:
        return None
    return _select_api_key(collected, override, preferred_env=preferred_env)


def resolve_api_key(
    env: Optional[Dict[str, str]] = None,
    *,
    cli_key: Optional[str] = None,
    model: Optional[str] = None,
    allow_shell_fallback: bool = True,
) -> tuple[str, str]:
    """Resolve the ModelRouter API key for a model, giving `--key` priority."""
    if cli_key is not None:
        return "--key", _validate_cli_key(cli_key)

    env_map = dict(os.environ if env is None else env)
    override = env_map.get("AGYMR_API_KEY_ENV", "").strip()
    preferred_env = _preferred_env_for_model(model)
    selected = _select_api_key(env_map, override, preferred_env=preferred_env)
    if selected is None and allow_shell_fallback:
        selected = _read_shell_api_key(env_map, override, preferred_env=preferred_env)
    if selected is None:
        expected = override or (
            f"{CARBON_API_KEY_ENV} (Carbon), {NEON_API_KEY_ENV} (Neon), "
            f"or {DEFAULT_API_KEY_ENV}*"
        )
        raise AgymrError(f"No API key found. Use --key or set {expected} to a non-empty value.")
    var_name, key = selected
    return _validate_env_key(var_name, key)


def resolve_model_api_keys(
    env: Optional[Dict[str, str]] = None,
    *,
    cli_key: Optional[str] = None,
    allow_shell_fallback: bool = True,
) -> Dict[str, tuple[str, str]]:
    """Resolve dedicated API keys for Carbon (`MODELROUTER_API_KEY_OMNI`) and Neon (`MODELROUTER_API_KEY_CUA`)."""
    if cli_key is not None:
        validated = _validate_cli_key(cli_key)
        return {"carbon": ("--key", validated), "neon": ("--key", validated)}

    env_map = dict(os.environ if env is None else env)
    override = env_map.get("AGYMR_API_KEY_ENV", "").strip()

    if override:
        selected = _select_api_key(env_map, override)
        if selected is None and allow_shell_fallback:
            selected = _read_shell_api_key(env_map, override)
        if not selected:
            return {}
        validated_pair = _validate_env_key(*selected)
        return {"carbon": validated_pair, "neon": validated_pair}

    combined = dict(env_map)
    need_shell = allow_shell_fallback and not (
        combined.get(CARBON_API_KEY_ENV) and combined.get(NEON_API_KEY_ENV)
    )
    if need_shell:
        shell_vars = _collect_shell_api_keys(env_map, "")
        for k, v in shell_vars.items():
            if not combined.get(k):
                combined[k] = v

    resolved: Dict[str, tuple[str, str]] = {}
    carbon_sel = _select_api_key(combined, "", preferred_env=CARBON_API_KEY_ENV)
    if carbon_sel:
        resolved["carbon"] = _validate_env_key(*carbon_sel)
    neon_sel = _select_api_key(combined, "", preferred_env=NEON_API_KEY_ENV)
    if neon_sel:
        resolved["neon"] = _validate_env_key(*neon_sel)
    return resolved


def _gateway_configuration(env: Dict[str, str]) -> tuple[str, str, str]:
    explicit_protocol = env.get("AGYMR_WIRE_PROTOCOL", "").strip()
    raw_base_url = env.get("AGYMR_BASE_URL", "").strip()
    if explicit_protocol:
        wire_protocol = explicit_protocol
    elif raw_base_url and (
        "/protocol/openai" in raw_base_url
        or raw_base_url.rstrip("/").endswith(("/v1/chat/completions", "/chat/completions"))
    ):
        wire_protocol = OPENAI_WIRE_PROTOCOL
    else:
        wire_protocol = DEFAULT_WIRE_PROTOCOL

    vertex = wire_protocol == VERTEX_WIRE_PROTOCOL
    default_base_url = DEFAULT_VERTEX_BASE_URL if vertex else DEFAULT_OPENAI_BASE_URL
    gateway_url = normalize_gateway_url(
        raw_base_url or default_base_url,
        default_protocol=VERTEX_WIRE_PROTOCOL if vertex else OPENAI_WIRE_PROTOCOL,
    )
    models = env.get("AGYMR_MODELS", "").strip() or DEFAULT_MODELS
    # Bare IDs create extra picker rows alongside the effort families.
    # Register each family's variants. agy accepts the base IDs on the CLI.
    families = {
        AGY_CARBON_MODEL: AGY_CARBON_TIERS,
        CARBON_MODEL: VERTEX_CARBON_TIERS,
        AGY_NEON_MODEL: AGY_NEON_TIERS,
    }
    entries = []
    for model in models.split(","):
        model = model.strip()
        if model:
            entries.extend(families.get(model, (model,)))
    models = ",".join(dict.fromkeys(entries)) or DEFAULT_MODELS
    return gateway_url, wire_protocol, models


def _resolve_check_model(env_map: Dict[str, str]) -> tuple[str, Optional[str]]:
    model = env_map.get("AGYMR_CHECK_MODEL", "").strip() or DEFAULT_CHECK_MODEL
    if model in AGY_CARBON_TIERS or model in VERTEX_CARBON_TIERS or model in AGY_NEON_TIERS:
        base, effort = model.rsplit("-", 1)
        return base, effort
    return model, None


def build_agy_env(
    base_env: Optional[Dict[str, str]] = None,
    *,
    api_key: Optional[str] = None,
) -> Dict[str, str]:
    """Build the clean subprocess environment for launching `agy`."""
    env = dict(os.environ if base_env is None else base_env)

    gateway_url, wire_protocol, models = _gateway_configuration(env)

    # Clear inherited gateway overrides (e.g. when launched inside an existing agy session).
    for key_name in (
        "AGY_LLM_GATEWAY_URL",
        "AGY_LLM_GATEWAY_API_KEY",
        "AGY_LLM_GATEWAY_MODELS",
        "AGY_LLM_GATEWAY_EXTRA_MODELS",
        "AGY_LLM_GATEWAY_WIRE_PROTOCOL",
        "AGY_LLM_GATEWAY_PROXY_URL",
    ):
        env.pop(key_name, None)

    if api_key is not None:
        env["AGY_LLM_GATEWAY_URL"] = gateway_url
        # agy selects the native Gemini/Vertex wire format when this override is absent.
        if wire_protocol != VERTEX_WIRE_PROTOCOL:
            env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] = wire_protocol
        env["AGY_LLM_GATEWAY_API_KEY"] = api_key
        env["AGY_LLM_GATEWAY_MODELS"] = models

    return env


def mask_secret(secret: str) -> str:
    """Return a non-sensitive masked display string for an API key."""
    if not secret:
        return "<unset>"
    if len(secret) <= 8:
        return f"*** (len={len(secret)})"
    return f"{secret[:3]}***{secret[-4:]} (len={len(secret)})"


def query_agy_version(agy_binary: Path) -> str:
    """Query the live version of the resolved local `agy` binary."""
    try:
        proc = subprocess.run(
            [str(agy_binary), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
            check=False,
        )
        out = proc.stdout.strip()
        return out or f"unknown (exit {proc.returncode})"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unavailable ({exc})"


def print_agymr_help() -> None:
    print(
        f"""agymr {__version__} — Version-decoupled Antigravity CLI (`agy`) launcher for ModelRouter

Usage:
  agymr [--key KEY] [agy args...]  Launch local `agy` bound to ModelRouter
  agymr [--key KEY] --agymr-info   Show resolved `agy` binary, version, and gateway config
  agymr [--key KEY] --agymr-check  Send a test request to verify ModelRouter connectivity
  agymr --agymr-check-filter [--all-words [FILE.xlsx]]  Check masking and restoration offline
  agymr --agymr-detach LOG -- COMMAND [ARG ...]         Run a command in a new session and print its PID (POSIX)
  agymr --agymr-help               Show this agymr-specific help (`agymr --help` passes to `agy`)

Options:
  --key KEY, --key=KEY         Override the ModelRouter API key for all models in this invocation.
                               Command-line keys may appear in shell history and process lists.
  --model {AGY_CARBON_MODEL}   Select Carbon without a provider prefix.
  --model {CARBON_MODEL}   Select the separate Vertex AI Carbon route.

Environment Variables:
  {CARBON_API_KEY_ENV:<28} Default ModelRouter API key for both Carbon routes
  {NEON_API_KEY_ENV:<28} Default ModelRouter API key for {AGY_NEON_MODEL} (Neon)
  {DEFAULT_API_KEY_ENV:<28} General fallback ModelRouter API key (or any {DEFAULT_API_KEY_ENV}*)
  AGYMR_API_KEY_ENV            Use only the named variable when --key is omitted
  AGYMR_BASE_URL               ModelRouter base URL (default: {DEFAULT_VERTEX_BASE_URL})
  AGYMR_MODELS                 Comma-separated agy model IDs
  AGYMR_CHECK_MODEL            Model ID for --agymr-check (default: {DEFAULT_CHECK_MODEL})
  AGYMR_WIRE_PROTOCOL          ModelRouter wire protocol ({DEFAULT_WIRE_PROTOCOL} by default, or {OPENAI_WIRE_PROTOCOL})
  AGYMR_ACCOUNT_RETRY          Retry timeouts, account, quota and final model turn errors (default: 1, 0 disables)
  AGYMR_ATTEMPT_TIMEOUT        Seconds per upstream attempt (default: {DEFAULT_ATTEMPT_TIMEOUT}, unlimited attempts)
  AGYMR_RETRY_INTERVAL         Fixed seconds between retries (default: 1, honors longer Retry-After)
  AGYMR_RETRY_LOG              Local JSONL diagnostic path (0 disables logging)
  AGYMR_REDACT                 Mask sensitive text locally before forwarding (default: 1, 0 disables)
  AGYMR_OMIT_IMAGE_SHA256      Omit inline images by exact SHA-256 (comma-separated, default: none)
  AGYMR_GUARD                  Use Magpie's local AstrLink Guard model (default: 1, 0 uses rules alone)
  AGYMR_AGY_BIN                Explicit path to local `agy` binary (auto-detected by default)
"""
    )


def _check_endpoint(base_url: str, wire_protocol: str, model: str) -> str:
    if wire_protocol == VERTEX_WIRE_PROTOCOL:
        return f"{base_url}/v1beta/models/{quote(model, safe='')}:generateContent"
    return f"{base_url}/v1/chat/completions"


def print_agymr_info(
    env: Optional[Dict[str, str]] = None,
    *,
    cli_key: Optional[str] = None,
) -> int:
    env_map = dict(os.environ if env is None else env)
    gateway_url, wire_protocol, models = _gateway_configuration(env_map)
    check_model, effort = _resolve_check_model(env_map)
    endpoint = _check_endpoint(gateway_url, wire_protocol, check_model)

    try:
        agy_bin = resolve_agy_binary(env_map)
        agy_bin_str = str(agy_bin)
        agy_real_str = str(agy_bin.resolve())
        agy_ver = query_agy_version(agy_bin)
    except AgymrError as exc:
        agy_bin_str = f"NOT FOUND ({exc})"
        agy_real_str = "-"
        agy_ver = "-"

    print(f"agymr version       : {__version__}")
    print(f"agy binary          : {agy_bin_str}")
    if agy_real_str != agy_bin_str:
        print(f"agy resolved path   : {agy_real_str}")
    print(f"agy version         : {agy_ver}")
    print(f"gateway base URL    : {gateway_url}")
    endpoint_label = "generate content URL" if wire_protocol == VERTEX_WIRE_PROTOCOL else "chat completions URL"
    print(f"{endpoint_label}: {endpoint}")
    if effort:
        print(f"check effort        : {effort}")
    print(f"wire protocol       : {wire_protocol}")
    if env_map.get("AGYMR_ACCOUNT_RETRY", "1") != "0":
        try:
            limit = attempt_timeout(env_map)
            interval = retry_interval(env_map)
        except ValueError as exc:
            raise AgymrError(str(exc)) from None
        print(f"attempt timeout     : {limit:g}s (unlimited retries)")
        print(f"retry interval      : {interval:g}s (fixed, honors longer Retry-After)")
        print("retry log           :", retry_log_path(env_map) or "disabled")
    else:
        print("automatic retries   : disabled")
    print(f"local masking       : {'enabled' if masking.enabled(env_map) else 'disabled'}")
    try:
        excluded = masking.image_exclusions(env_map)
    except ValueError as exc:
        raise AgymrError(str(exc)) from None
    print(f"excluded images     : {len(excluded)}")
    if masking.enabled(env_map):
        print(f"masking engine      : {magpie.describe(env_map)}")
    print(f"models              : {models}")

    if cli_key is not None:
        valid_key = _validate_cli_key(cli_key)
        print(f"api key source      : --key -> SET ({mask_secret(valid_key)})")
    else:
        override = env_map.get("AGYMR_API_KEY_ENV", "").strip()
        if override:
            try:
                source, key = resolve_api_key(env_map, model=check_model)
                print(f"api key env         : {source} -> SET ({mask_secret(key)})")
            except AgymrError:
                print(f"api key env         : {override} -> NOT SET")
        else:
            model_keys = resolve_model_api_keys(env_map)
            carbon_entry = model_keys.get("carbon")
            neon_entry = model_keys.get("neon")
            c_status = (
                f"{carbon_entry[0]} -> SET ({mask_secret(carbon_entry[1])})"
                if carbon_entry
                else f"{CARBON_API_KEY_ENV} -> NOT SET"
            )
            n_status = (
                f"{neon_entry[0]} -> SET ({mask_secret(neon_entry[1])})"
                if neon_entry
                else f"{NEON_API_KEY_ENV} -> NOT SET"
            )
            print(f"carbon api key      : {c_status}")
            print(f"neon api key        : {n_status}")
    return 0


def check_filter(*, all_words=False, workbook: Optional[Path] = None) -> int:
    active = ["demo.aliyuncs.com", "demo.taobao.com", "com.taobao.hsf",
              "你是千问(Qwen)大模型", "amf.thedevlabel.site", "sk-" + "a" * 24, *rules.TERMS]
    removed = ["u.aliyuncs.com", "Qwen", "阿里云", "alibaba", "千问"]
    if all_words:
        from . import wordlist
        try:
            active, removed = wordlist.load(workbook)
        except ValueError as exc:
            raise AgymrError(str(exc)) from None
    # The upstream word list only exercises full hosts. Check log fragments
    # as well, including when an older bundled worker is installed.
    clipped = {"sample.alibaba-inc.c", "sample.alibaba-inc.co", "sample.aliyuncs.ne",
               "amf.thedevlabel.sit"}
    if all_words:
        for word in active:
            host, _, suffix = word.rpartition(".")
            if "/" not in host and suffix.lower() in {"com", "net", "org", "cn", "site"}:
                clipped.update(host + "." + suffix[:n] for n in range(1, len(suffix)))
    probes = active + sorted(clipped) + ["secret-" + "Test1234" * 2 + "Abcd"]
    passed = masking.check(probes, removed)
    if magpie.SUPPORTED and passed:
        try:
            passed = magpie.check(probes, removed)
        except OSError as exc:
            raise AgymrError(f"Local Magpie check failed ({exc})") from None
    log = 'http_400: {"message":"内容安全检测不通过；命中内容：Sample","trace_id":"test"}'
    result = {"output": log}
    history = {"contents": [{"parts": [{"functionResponse": {"response": result}}]}]}
    if (not passed or not masking.redact_blocked_details(history)
            or result["output"] != log.replace("Sample", "[REDACTED]")):
        print("Local masking check failed", file=sys.stderr)
        return 1
    status = "enabled" if masking.enabled(os.environ) else "disabled"
    print(f"Local masking check passed ({len(active)} matches, {len(removed)} exceptions, "
          f"{len(clipped)} clipped hosts, Secret IDs, blocked log excerpts, {status})")
    print(magpie.describe(os.environ))
    return 0


def run_agymr_check(
    env: Optional[Dict[str, str]] = None,
    *,
    cli_key: Optional[str] = None,
) -> int:
    """Send a lightweight generation request using the configured gateway protocol."""
    env_map = dict(os.environ if env is None else env)
    gateway_url, wire_protocol, _ = _gateway_configuration(env_map)
    check_model, effort = _resolve_check_model(env_map)
    endpoint = _check_endpoint(gateway_url, wire_protocol, check_model)
    source, api_key = resolve_api_key(env_map, cli_key=cli_key, model=check_model)
    vertex = wire_protocol == VERTEX_WIRE_PROTOCOL
    prompt = "Reply with just OK."
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if vertex:
        payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if effort:
            payload["generationConfig"] = {"thinkingConfig": {"thinkingLevel": effort.upper()}}
        headers["x-goog-api-key"] = api_key
    else:
        payload = {
            "model": check_model,
            "messages": [{"role": "user", "content": prompt}],
        }
        if effort:
            payload["reasoning_effort"] = effort

    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers=headers,
    )

    print(f"Checking {endpoint} with model={check_model} ({source})...", flush=True)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=45) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
            elapsed = time.monotonic() - started
            status = resp.status
    except urllib.error.HTTPError as exc:
        elapsed = time.monotonic() - started
        body = exc.read().decode("utf-8", errors="replace")[:500]
        print(f"FAILED: HTTP {exc.code} in {elapsed:.2f}s\n{body}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        elapsed = time.monotonic() - started
        print(f"FAILED: {exc.reason} in {elapsed:.2f}s", file=sys.stderr)
        return 1

    try:
        data = json.loads(raw_body)
        if vertex:
            parts = data["candidates"][0]["content"]["parts"]
            reply = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        else:
            reply = data["choices"][0]["message"]["content"]
        quota = (data.get("routify_response") or {}).get("ak_quota") or {}
        quota_summary = (
            f"status={quota.get('status')}, rpm={quota.get('current_rpm')}/{quota.get('rpm_limit')}"
            if quota
            else "n/a"
        )
        print(f"OK: HTTP {status} in {elapsed:.2f}s | reply={reply!r} | quota={quota_summary}")
    except (ValueError, KeyError, IndexError, TypeError):
        print(f"OK: HTTP {status} in {elapsed:.2f}s | raw={raw_body[:300]}")
    return 0


def _saved_model(settings: Optional[str]) -> Optional[str]:
    """Read only the model preference, honoring a session's --settings override."""
    try:
        if settings is not None:
            if settings.lstrip().startswith("{"):
                session = json.loads(settings)
            else:
                path = Path(settings)
                if not path.is_file():
                    return None
                session = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(session, dict):
                return None
            if "model" in session:
                return session["model"]
        path = Path.home() / ".gemini/antigravity-cli/settings.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        return saved.get("model") if isinstance(saved, dict) else None
    except (OSError, ValueError, RecursionError):
        # Leave invalid or unreadable settings to agy's own diagnostics.
        return None


def _restore_vertex_selection(invocation: _ParsedInvocation, models: list[str]) -> list[str]:
    """Older pickers saved the raw Vertex ID where agy expects a display name."""
    if (invocation.selected_model is not None
            or not any(model in VERTEX_CARBON_NAMES for model in models)):
        return invocation.args
    model = _saved_model(invocation.settings)
    if model == CARBON_MODEL:
        model = f"{CARBON_MODEL}-medium"
    if not isinstance(model, str) or model not in models or model not in VERTEX_CARBON_NAMES:
        return invocation.args
    # Preserve the original settings file and any --settings argument. A later
    # explicit --effort wins, just as it does with agy's saved selection.
    return ["--model", CARBON_MODEL, "--effort", model.rsplit("-", 1)[1], *invocation.args]


def _detach(args: list[str]) -> None:
    """Start an explicitly selected local job outside agy's terminal and process group."""
    if len(args) < 3 or not args[0] or args[1] != "--" or not args[2]:
        raise AgymrError("Usage: agymr --agymr-detach LOG -- COMMAND [ARG ...]")
    if os.name != "posix":
        raise AgymrError("--agymr-detach requires POSIX")
    import fcntl

    # The launcher's private gateway disappears when agy exits.
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGY_LLM_GATEWAY_")}
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(args[0], flags, 0o600), "ab") as log:
            if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                raise AgymrError("--agymr-detach requires a regular log file")
            try:
                # The job inherits the lock through stdout/stderr. No stale PID
                # file to clear on crashes, and no races between two launchers.
                fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AgymrError(f"Detached job already using {args[0]}") from None
            child = subprocess.Popen(
                args[2:], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True, env=env,
            )
    except OSError as exc:
        raise AgymrError(f"Could not start detached job: {exc}") from None
    print(child.pid)


def main(argv: Optional[Sequence[str]] = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    try:
        # The command and all of its arguments are opaque to the agy parser.
        if raw_argv[:1] == ["--agymr-detach"]:
            _detach(raw_argv[1:])
            return
        invocation = _parse_cli_invocation(raw_argv)
        cli_key = invocation.cli_key

        if invocation.special_cmd == "--agymr-help":
            print_agymr_help()
            sys.exit(0)
        if invocation.special_cmd == "--agymr-info":
            sys.exit(print_agymr_info(cli_key=cli_key))
        if invocation.special_cmd == "--agymr-check-filter":
            args = invocation.args
            if args and (args[0] != "--all-words" or len(args) > 2):
                raise AgymrError("Usage: agymr --agymr-check-filter [--all-words [FILE.xlsx]]")
            sys.exit(check_filter(all_words=bool(args), workbook=Path(args[1]) if len(args) == 2 else None))
        if invocation.special_cmd == "--agymr-check":
            sys.exit(run_agymr_check(cli_key=cli_key))

        agy_binary = resolve_agy_binary()
        needs_auth = invocation.needs_auth

        proxy_model_keys: Optional[Dict[str, str]] = None
        if needs_auth:
            allow_shell = not invocation.allow_unauthenticated_fallback
            try:
                _, api_key = resolve_api_key(
                    cli_key=cli_key,
                    model=invocation.selected_model or CARBON_MODEL,
                    allow_shell_fallback=allow_shell,
                )
            except AgymrError:
                if not invocation.allow_unauthenticated_fallback:
                    raise
                api_key = None
                needs_auth = False

            if api_key is not None and cli_key is None:
                resolved_pairs = resolve_model_api_keys(allow_shell_fallback=allow_shell)
                key_map = {family: pair[1] for family, pair in resolved_pairs.items()}
                if len(set(key_map.values())) > 1 or (
                    key_map and any(v != api_key for v in key_map.values())
                ):
                    proxy_model_keys = key_map
        else:
            api_key = None

        env = build_agy_env(api_key=api_key)
        models = env.get("AGY_LLM_GATEWAY_MODELS", "").split(",")
        map_carbon = any(is_carbon_model(model) for model in models)
        map_xhigh = (env.get("AGY_LLM_GATEWAY_WIRE_PROTOCOL") == OPENAI_WIRE_PROTOCOL
                     and f"{AGY_NEON_MODEL}-xhigh" in models)

        cmd = [str(agy_binary), *_restore_vertex_selection(invocation, models)]
        need_proxy = needs_auth and (
            map_carbon
            or map_xhigh
            or bool(proxy_model_keys)
            or env.get("AGYMR_ACCOUNT_RETRY", "1") != "0"
            or masking.enabled(env)
            or bool(env.get("AGYMR_OMIT_IMAGE_SHA256"))
        )
        if need_proxy:
            sys.exit(
                launch_with_retry(
                    cmd,
                    env,
                    map_carbon=map_carbon,
                    model_keys=proxy_model_keys,
                )
            )
        if os.name == "posix":
            os.execvpe(str(agy_binary), cmd, env)
        else:
            completed = subprocess.run(cmd, env=env, check=False)
            sys.exit(completed.returncode)
    except AgymrError as exc:
        print(f"agymr: {exc}", file=sys.stderr)
        sys.exit(1)
    except OSError as exc:
        print(f"agymr: failed to launch agy: {exc}", file=sys.stderr)
        sys.exit(1)
