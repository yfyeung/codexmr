"""Read existing codexmr installations and keep per-launch credentials in memory."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import getpass
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit

ASSETS = Path(__file__).with_name('assets')
_CONFIG_DIR = 'config/magpie'  # Reuse saved credentials, filters and exceptions.
_OLD_UPSTREAM = 'https://routify-pub.alibaba-inc.com/protocol/openai/v1'


@dataclass(frozen=True)
class Configuration:
    root: Path
    profile_path: Path
    catalog_path: Path
    provider: dict = field(repr=False)
    settings: dict = field(repr=False)

    @property
    def config_dir(self):
        return self.root / _CONFIG_DIR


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


def _read_key():
    key = os.environ.get('MODELROUTER_API_KEY', '')
    if not key.strip() and sys.stdin.isatty():
        key = getpass.getpass('请输入 ModelRouter 密钥：')
    return key.strip()


def profile(cfg):
    # Endpoint overrides are supplied on every launch. Keep the provider ID
    # stable so Codex can resume sessions created with the previous wrapper.
    defaults = _json(ASSETS / 'profile.json')
    defaults['model_catalog_json'] = str(cfg.catalog_path)
    lines = [f'{name} = {json.dumps(value, ensure_ascii=False)}' for name, value in defaults.items()]
    lines.extend(['', '[model_providers.magpie_mr]', 'name = "ModelRouter"',
                  'wire_api = "responses"', 'requires_openai_auth = false',
                  'env_key = "MAGPIE_CODEXMR_KEY"', 'supports_websockets = false',
                  'request_max_retries = 100', 'stream_max_retries = 100',
                  'stream_idle_timeout_ms = 1800000', ''])
    return '\n'.join(lines).encode()


def _registration(root):
    for name in ('installation.json', '.installation.pending.json'):
        path = root / name
        if path.is_file():
            record = _json(path)
            if (not isinstance(record, dict) or record.get('owner') not in ('codexmr-migration', 'codexmr-pip')
                    or not isinstance(record.get('profile_path'), str) or not record['profile_path']):
                raise ValueError(f'请检查安装登记文件 {path}')
            return record
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
    return {'format': 2, 'owner': 'codexmr-pip', 'prefix': str(root),
            'profile_path': str(home / 'magpie-mr.config.toml'), 'codex_home': str(home)}


def _providers(path, record):
    if not path.is_file():
        provider = _json(ASSETS / 'provider.json')
        if record.get('upstream_url'):
            provider['responses'] = record['upstream_url']
        return {'providers': [provider]}, provider
    data = _json(path)
    providers = data.get('providers') if isinstance(data, dict) else None
    if not isinstance(providers, list):
        raise ValueError(f'请检查模型配置 {path}')
    for provider in providers:
        if isinstance(provider, dict) and provider.get('id') == 'codex-upstream':
            return data, provider
    raise ValueError('模型配置中缺少 codex-upstream')


def _endpoint(value):
    if isinstance(value, str) and not any(c.isspace() for c in value):
        try:
            url = urlsplit(value)
            if (url.scheme in ('http', 'https') and url.hostname and url.port != 0
                    and url.username is None and url.password is None and not url.query and not url.fragment):
                return value.rstrip('/')
        except ValueError:
            pass  # Don't echo malformed userinfo or port values.
    raise ValueError('请填写有效的 ModelRouter HTTP(S) 地址')


def _configuration(root, catalog, key=None):
    record = _registration(root)
    directory = root / _CONFIG_DIR
    settings_path = directory / 'settings.json'
    settings = _json(settings_path) if settings_path.is_file() else {}
    if not isinstance(settings, dict):
        raise ValueError(f'请检查滤网配置 {settings_path}')

    target = directory / 'providers.json'
    data, provider = _providers(target, record)
    endpoint = _endpoint(provider.get('responses'))
    upgrade = endpoint == _OLD_UPSTREAM
    provider['responses'] = _json(ASSETS / 'provider.json')['responses'] if upgrade else endpoint
    if key is not None:
        provider['key'] = key
    elif not target.exists():
        provider['key'] = _read_key()
    secret = provider.get('key')
    if not isinstance(secret, str) or not secret or any(c.isspace() for c in secret):
        raise ValueError('请用 --key 指定本次密钥，或设置 MODELROUTER_API_KEY 以初始化默认密钥')

    cfg = Configuration(root, Path(record['profile_path']), catalog, provider, settings)
    if key is not None:
        return cfg

    marker = root / 'installation.json'
    pending = root / '.installation.pending.json'
    if not marker.exists():
        _write(pending, _encoded(record))
    if not target.exists():
        _write(target, _encoded(data))
    elif upgrade:
        _write(target, _encoded(data), replace=True)
    if not marker.exists():
        _write(cfg.profile_path, profile(cfg))
        _write(marker, _encoded(record))
        pending.unlink(missing_ok=True)
    return cfg


def load():
    """Initialize the default account once, serializing first-run and upgrade writes."""
    root = default_prefix()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / '.config.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _configuration(root, root / 'cache/codex-models.json')


@contextmanager
def session(key):
    """Override only the in-memory provider when a launch supplies its own key."""
    if key is None:
        yield load()
    else:
        with tempfile.TemporaryDirectory(prefix='codexmr-') as folder:
            yield _configuration(default_prefix(), Path(folder) / 'codex-models.json', key)
