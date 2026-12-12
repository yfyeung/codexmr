"""Manage codexmr's private Magpie gateway and its existing installation."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import getpass
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

ASSETS = Path(__file__).with_name('assets')
VENDOR = Path(__file__).with_name('vendor') / 'magpie'
PLUGIN = 'codexmr-metadata-privacy.middleware.mjs'
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass(frozen=True)
class Configuration:
    root: Path
    profile_path: Path
    gateway_port: int
    web_port: int

    @property
    def gateway_url(self):
        return f'http://127.0.0.1:{self.gateway_port}/v1'

    @property
    def catalog_path(self):
        return self.root / 'cache/codex-models.json'

    @property
    def config_dir(self):
        return self.root / 'config/magpie'


def default_prefix():
    default = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / 'codexmr'
    return Path(os.environ.get('CODEXMR_PREFIX') or default).expanduser().resolve()


def _json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _encoded(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + '\n').encode()


def _write(path, data, *, replace=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.codexmr-')
    try:
        with os.fdopen(fd, 'wb') as dest:
            dest.write(data)
            dest.flush()
            os.fsync(dest.fileno())
        if replace:
            os.replace(name, path)
        else:
            try:
                os.link(name, path)
            except FileExistsError:
                pass
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _lock(root, name):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / name).open('a') as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def _read_key(key_file):
    key = Path(key_file).expanduser().read_text() if key_file else os.environ.get('MODELROUTER_API_KEY', '')
    if not key.strip() and not key_file and sys.stdin.isatty():
        key = getpass.getpass('请输入 ModelRouter 密钥：')
    key = key.strip()
    if not key or any(c.isspace() for c in key):
        raise ValueError('请设置 MODELROUTER_API_KEY 或用 --key-file 指定密钥文件')
    return key


def _profile(cfg):
    defaults = _json(ASSETS / 'profile.json')
    defaults['model_catalog_json'] = str(cfg.catalog_path)
    lines = [f'{name} = {json.dumps(value, ensure_ascii=False)}' for name, value in defaults.items()]
    lines.extend(['', '[model_providers.magpie_mr]', 'name = "ModelRouter via Magpie"',
                  f'base_url = "{cfg.gateway_url}"', 'wire_api = "responses"',
                  'requires_openai_auth = false', 'env_key = "MAGPIE_CODEXMR_KEY"',
                  f'model_catalog_url = "{cfg.gateway_url}/codex/models"',
                  'request_max_retries = 100', 'stream_max_retries = 100',
                  'stream_idle_timeout_ms = 1800000', ''])
    return '\n'.join(lines).encode()


def _registered(root, path):
    data = _json(path)
    if data.get('owner') not in ('codexmr-migration', 'codexmr-pip'):
        raise ValueError(f'请检查安装登记文件 {path}')
    return Configuration(root, Path(data['profile_path']), int(data['gateway_port']), int(data['web_port']))


def load(*, key_file=None, upstream_url=None, gateway_port=3425, web_port=3430):
    root = default_prefix()
    marker = root / 'installation.json'
    if marker.is_file():
        return _registered(root, marker)
    with _lock(root, '.config.lock'):
        if marker.exists():
            return _registered(root, marker)
        pending = root / '.installation.pending.json'
        if pending.exists():
            cfg = _registered(root, pending)
            upstream_url = _json(pending).get('upstream_url')
        else:
            if not (1 <= gateway_port <= 65535 and 1 <= web_port <= 65535 and gateway_port != web_port):
                raise ValueError('网关和网页端口应为 1 至 65535 之间的两个不同整数')
            profile_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
            cfg = Configuration(root, profile_home / 'magpie-mr.config.toml', gateway_port, web_port)
        provider = _json(ASSETS / 'provider.json')
        if upstream_url is not None:
            url = urlsplit(upstream_url)
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
                raise ValueError('请填写有效的 ModelRouter HTTP(S) 地址')
            provider['responses'] = upstream_url.rstrip('/')
        target = cfg.config_dir / 'providers.json'
        if not target.exists():
            provider['key'] = _read_key(key_file)
        record = {'format': 1, 'owner': 'codexmr-pip', 'prefix': str(root),
                  'profile_path': str(cfg.profile_path), 'codex_home': str(cfg.profile_path.parent),
                  'gateway_port': cfg.gateway_port, 'web_port': cfg.web_port}
        _write(pending, _encoded(dict(record, upstream_url=upstream_url)))
        if 'key' in provider:
            _write(target, _encoded({'providers': [provider]}))
        plugin = root / 'middleware' / PLUGIN
        _write(plugin, (ASSETS / PLUGIN).read_bytes())
        _write(cfg.config_dir / 'settings.json', (ASSETS / 'settings.json').read_bytes())
        _write(cfg.config_dir / 'plugins.yml', b'preset: essentials\nsettled: 1\n')
        _write(cfg.config_dir / 'plugins.json', _encoded({'plugins': [{'spec': str(plugin)}]}))
        _write(cfg.config_dir / 'web.key', (secrets.token_urlsafe(32) + '\n').encode())
        _write(cfg.profile_path, _profile(cfg))
        _write(marker, _encoded(record))
        pending.unlink(missing_ok=True)
        return cfg


def _owned(cfg, pid):
    if not isinstance(pid, int) or pid <= 1:
        return False
    proc = Path('/proc') / str(pid)
    try:
        executable = os.readlink(proc / 'exe').removesuffix(' (deleted)')
        # A virtualenv can be upgraded while its Magpie process keeps serving.
        if Path(executable).name != 'magpie':
            return False
        return os.fsencode('XDG_CONFIG_HOME=' + str(cfg.root / 'config')) in (proc / 'environ').read_bytes().split(b'\0')
    except OSError:
        return False


def status(cfg):
    try:
        with HTTP.open(cfg.gateway_url.removesuffix('/v1') + '/', timeout=1) as response:
            info = json.load(response)
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or info.get('name') != 'magpie' or not _owned(cfg, info.get('pid')):
        raise RuntimeError(f'网关端口 {cfg.gateway_port} 已有其他服务')
    return info


def _version_tuple(value):
    try:
        return tuple(int(part) for part in value.strip().removeprefix('magpie ').split('.'))
    except ValueError:
        return ()


def _prepare_gateway(cfg, running):
    # The migration bundle's running gateway reexecs this exact path when idle.
    # New installations run the wheel's static binary directly.
    legacy = cfg.root / 'payload/magpie'
    if not legacy.is_file() and not running:
        return VENDOR
    bundled = subprocess.check_output([VENDOR, '--version'], text=True, timeout=10).strip()
    required = _version_tuple(bundled)
    if not required:
        raise RuntimeError('无法读取包内 Magpie 版本')
    selected = VENDOR
    if legacy.is_file():
        on_disk = subprocess.check_output([legacy, '--version'], text=True, timeout=10).strip()
        if _version_tuple(on_disk) < required:
            fd, name = tempfile.mkstemp(dir=legacy.parent, prefix='.magpie-')
            try:
                with os.fdopen(fd, 'wb') as out, VENDOR.open('rb') as source:
                    shutil.copyfileobj(source, out)
                    out.flush()
                    os.fchmod(out.fileno(), 0o755)
                    os.fsync(out.fileno())
                os.replace(name, legacy)
            finally:
                Path(name).unlink(missing_ok=True)
        selected = legacy
    if running and _version_tuple(running.get('version', '')) < required:
        request = urllib.request.Request(cfg.gateway_url + '/magpie/restart',
                                         data=json.dumps({'version': bundled.split()[-1]}).encode(),
                                         headers={'Content-Type': 'application/json'})
        with HTTP.open(request, timeout=5) as response:
            change = json.load(response)
        if change.get('state') not in ('waiting', 'restarting'):
            raise RuntimeError('请在当前会话结束后执行 codexmr-ctl stop，再启动 codexmr')
    return selected


def _replace_old_upstream(cfg):
    path = cfg.config_dir / 'providers.json'
    previous = 'https://routify-pub.alibaba-inc.com/protocol/openai/v1'
    with _lock(cfg.root, '.config.lock'):
        if not path.is_file():
            return
        data = _json(path)
        for provider in data['providers']:
            if provider.get('id') == 'codex-upstream' and provider.get('responses') == previous:
                provider['responses'] = _json(ASSETS / 'provider.json')['responses']
                _write(path, _encoded(data), replace=True)
                return


def start(cfg):
    with _lock(cfg.root, 'start.lock'):
        _replace_old_upstream(cfg)
        info = status(cfg)
        binary = _prepare_gateway(cfg, info)
        if info:
            return info
        for port in (cfg.gateway_port, cfg.web_port):
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(('127.0.0.1', port))
                except OSError as error:
                    raise RuntimeError(f'端口 {port} 已有其他服务') from error
        env = {key: value for key, value in os.environ.items() if not key.startswith('MAGPIE_')}
        for name in ('CONFIG', 'CACHE', 'DATA', 'STATE'):
            env[f'XDG_{name}_HOME'] = str(cfg.root / name.lower())
        env.update(MAGPIE_NO_ACCOUNTS='1', MAGPIE_WEB_KEY=(cfg.config_dir / 'web.key').read_text().strip(),
                   MAGPIE_ADDR=f'127.0.0.1:{cfg.gateway_port}')
        log = cfg.root / 'logs/gateway.log'
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with log.open('ab') as output:
            process = subprocess.Popen([binary, 'serve', f'--web=127.0.0.1:{cfg.web_port}'],
                                       cwd=cfg.root, env=env, start_new_session=True, umask=0o077,
                                       stdin=subprocess.DEVNULL, stdout=output, stderr=output)
        try:
            deadline = time.monotonic() + 30
            while process.poll() is None and time.monotonic() < deadline:
                info = status(cfg)
                if info and info.get('pid') == process.pid:
                    _write(cfg.root / 'gateway-process.json', _encoded({'pid': process.pid}), replace=True)
                    return info
                time.sleep(.1)
            raise RuntimeError(f'Magpie 启动失败，请查看 {log}')
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise


def stop(cfg):
    with _lock(cfg.root, 'start.lock'):
        info = status(cfg)
        marker = cfg.root / 'gateway-process.json'
        if not info and marker.exists():
            info = _json(marker)
        if not info or not _owned(cfg, info.get('pid')):
            return
        pid = info['pid']
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 30
        while _owned(cfg, pid):
            if time.monotonic() >= deadline:
                raise RuntimeError('Magpie 正在退出，请稍后重试')
            time.sleep(.1)
        marker.unlink(missing_ok=True)


def set_key(cfg, key_file=None):
    key = _read_key(key_file)
    path = cfg.config_dir / 'providers.json'
    with _lock(cfg.root, '.config.lock'):
        data = _json(path)
        for provider in data['providers']:
            if provider.get('id') == 'codex-upstream':
                provider['key'] = key
                _write(path, _encoded(data), replace=True)
                return
        raise ValueError('网关配置中缺少 codex-upstream')
