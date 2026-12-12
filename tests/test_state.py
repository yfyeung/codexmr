from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from codexmr import state


class StateTests(unittest.TestCase):
    def test_start_replaces_the_saved_default_endpoint(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {'CODEXMR_PREFIX': str(root / 'mr'), 'CODEX_HOME': str(root / 'codex'),
                   'MODELROUTER_API_KEY': 'test-key'}
            with patch.dict(os.environ, env):
                cfg = state.load(upstream_url='https://routify-pub.alibaba-inc.com/protocol/openai/v1')
            path = cfg.config_dir / 'providers.json'
            expected = json.loads(path.read_text())
            expected['providers'][0]['responses'] = 'https://routify.alibaba-inc.com/protocol/openai/v1'
            with patch.object(state, 'status', return_value={'pid': 123}), patch.object(state, '_prepare_gateway'):
                state.start(cfg)
            self.assertEqual(json.loads(path.read_text()), expected)

    def test_adopts_legacy_profile_and_gateway_without_rewriting_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / 'config/magpie'
            folder.mkdir(parents=True)
            profile = root / 'my-home/magpie-mr.config.toml'
            profile.parent.mkdir()
            profile.write_text('# existing choice\nmodel_reasoning_effort = "medium"\n')
            marker = {'owner': 'codexmr-migration', 'profile_path': str(profile),
                      'gateway_port': 5555, 'web_port': 5556, 'custom': {'preserve': True}}
            (root / 'installation.json').write_text(json.dumps(marker))
            for name in ('providers.json', 'settings.json', 'web.key', 'redact.key', 'plugins.json'):
                (folder / name).write_text('existing ' + name)
            paths = [root / 'installation.json', profile, *folder.iterdir()]
            before = [p.read_bytes() for p in paths]
            with patch.dict(os.environ, {'CODEXMR_PREFIX': temp, 'MODELROUTER_API_KEY': ''}):
                cfg = state.load(key_file=root / 'missing', gateway_port=4001)
            self.assertEqual((cfg.profile_path, cfg.gateway_port, cfg.web_port), (profile, 5555, 5556))
            self.assertEqual([p.read_bytes() for p in paths], before)

    def test_concurrent_initialization_and_key_change_preserve_existing_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profile_home = root / 'home'
            prefix = root / 'mr'
            environment = {'CODEXMR_PREFIX': str(prefix), 'CODEX_HOME': str(profile_home),
                           'MODELROUTER_API_KEY': 'first-test-value'}
            with patch.dict(os.environ, environment), ThreadPoolExecutor(4) as executor:
                configs = list(executor.map(lambda _: state.load(upstream_url='http://localhost:5000/v1',
                                                                 gateway_port=4001, web_port=4002), range(8)))
                cfg = configs[0]
                self.assertTrue(all(c == cfg for c in configs))
                providers = cfg.config_dir / 'providers.json'
                data = json.loads(providers.read_text())
                self.assertEqual(data['providers'][0]['key'], 'first-test-value')
                self.assertEqual(data['providers'][0]['responses'], 'http://localhost:5000/v1')
                data['providers'].append({'id': 'my-provider', 'key': 'unrelated-value'})
                providers.write_text(json.dumps(data))
                keyfile = root / 'test-key'
                keyfile.write_text('second-test-value\n')
                state.set_key(cfg, keyfile)
                data['providers'][0]['key'] = 'second-test-value'
                self.assertEqual(json.loads(providers.read_text()), data)
                self.assertEqual(providers.stat().st_mode & 0o777, 0o600)
                profile = tomllib.loads(cfg.profile_path.read_text())
                self.assertEqual(profile['model_catalog_json'], str(cfg.catalog_path))
                self.assertEqual(profile['model_providers']['magpie_mr']['base_url'], cfg.gateway_url)
                self.assertEqual(cfg, state.load())

    def test_interrupt_before_publishing_resumes_original_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {'CODEXMR_PREFIX': str(root / 'mr'), 'CODEX_HOME': str(root / 'codex'),
                   'MODELROUTER_API_KEY': 'test-only-key'}
            write = state._write

            def interrupt(path, data, **opts):
                if path.name == 'installation.json':
                    raise OSError('interrupted write')
                write(path, data, **opts)

            with patch.dict(os.environ, env):
                with patch.object(state, '_write', interrupt), self.assertRaises(OSError):
                    state.load(gateway_port=7123, web_port=7124, upstream_url='http://localhost:8800/v1')
                os.environ.pop('MODELROUTER_API_KEY')
                os.environ['CODEX_HOME'] = str(root / 'different')
                cfg = state.load()
                self.assertEqual((cfg.gateway_port, cfg.web_port), (7123, 7124))
                self.assertEqual(cfg.profile_path.parent, root / 'codex')
                self.assertEqual(json.loads((cfg.config_dir / 'providers.json').read_text())['providers'][0]['responses'],
                                 'http://localhost:8800/v1')
                self.assertFalse((cfg.root / '.installation.pending.json').exists())

    def test_old_gateway_program_is_upgraded_in_place(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = state.Configuration(root, root / "profile", 3425, 3430)
            old = root / "payload/magpie"
            old.parent.mkdir()
            old.write_text("#!/bin/sh\necho 'magpie 0.1.1'\n")
            old.chmod(0o755)
            new = root / "vendor/magpie"
            new.parent.mkdir()
            new.write_text("#!/bin/sh\necho 'magpie 0.1.2'\n")
            new.chmod(0o755)
            with patch.object(state, "VENDOR", new):
                self.assertEqual(state._prepare_gateway(cfg, None), old)
                self.assertEqual(old.read_bytes(), new.read_bytes())
                self.assertTrue(os.access(old, os.X_OK))
