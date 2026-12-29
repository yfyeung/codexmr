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
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / 'mr'
        self.directory = self.root / 'config/magpie'
        self.providers = self.directory / 'providers.json'
        self.marker = self.root / 'installation.json'
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.home), 'CODEX_HOME': str(self.home / 'codex'),
            'CODEXMR_PREFIX': str(self.root), 'MODELROUTER_API_KEY': 'saved-fixture',
        }))

    def test_concurrent_initialization_and_reuse(self):
        with ThreadPoolExecutor(4) as executor:
            configs = list(executor.map(lambda _: state.load(), range(8)))
        cfg = configs[0]
        self.assertTrue(all(c == cfg for c in configs))
        self.assertEqual(cfg.provider['key'], 'saved-fixture')
        self.assertEqual(cfg.settings, {})
        self.assertEqual(self.providers.stat().st_mode & 0o777, 0o600)
        self.assertEqual(cfg.profile_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.directory.iterdir()), [self.providers])
        self.assertFalse((self.root / 'payload').exists())
        self.assertFalse((self.root / 'middleware').exists())
        profile = tomllib.loads(cfg.profile_path.read_text())
        self.assertEqual(profile['model_catalog_json'], str(cfg.catalog_path))
        self.assertEqual(profile['model_provider'], 'magpie_mr')
        self.assertFalse(profile['model_providers']['magpie_mr']['supports_websockets'])
        self.assertNotIn('saved-fixture', repr(cfg) + cfg.profile_path.read_text())
        os.environ['MODELROUTER_API_KEY'] = 'different-key'
        with state.session(None) as shared:
            self.assertEqual(shared, cfg)

    def test_adopts_legacy_profile_and_custom_filter_settings_without_rewriting(self):
        self.directory.mkdir(parents=True)
        profile = self.home / 'other/magpie-mr.config.toml'
        profile.parent.mkdir()
        profile.write_text('# existing choice\nmodel_reasoning_effort = "medium"\n')
        marker = {'owner': 'codexmr-migration', 'profile_path': str(profile),
                  'gateway_port': 5555, 'web_port': 5556, 'custom': {'keep': True}}
        self.marker.write_text(json.dumps(marker))
        provider = {'id': 'codex-upstream', 'key': 'legacy', 'responses': 'http://localhost:8765/api/v1',
                    'models': ['custom'], 'headers': {'X-Custom': 'test'}}
        self.providers.write_text(json.dumps({'providers': [{'id': 'other'}, provider]}))
        settings = {'redact': False, 'redactRules': [{'kind': 'CUSTOM', 'regex': 'sample'}],
                    'redactAllow': ['keep-me'], 'redactModelOff': True, 'other': {'value': 1}}
        (self.directory / 'settings.json').write_text(json.dumps(settings))
        for name in ('web.key', 'redact.key', 'plugins.json'):
            (self.directory / name).write_text('existing ' + name)
        paths = [self.marker, profile, *self.directory.iterdir()]
        before = [p.read_bytes() for p in paths]
        for key in (None, 'temporary'):
            with self.subTest(private=bool(key)), state.session(key) as cfg:
                self.assertEqual(cfg.provider, dict(provider, key=key or 'legacy'))
                self.assertEqual(cfg.profile_path, profile)
                self.assertEqual(cfg.settings, settings)
                self.assertEqual(cfg.root, self.root)
        self.assertEqual([p.read_bytes() for p in paths], before)

    def test_private_first_run_does_not_persist_secrets_or_initialize_account(self):
        with self.assertRaises(KeyboardInterrupt), state.session('only-this-session') as cfg:
            self.assertEqual(cfg.root, self.root)
            self.assertFalse(cfg.profile_path.exists())
            self.assertEqual(cfg.provider['key'], 'only-this-session')
            self.assertNotIn('only-this-session', repr(cfg))
            self.assertEqual(list(cfg.catalog_path.parent.iterdir()), [])
            cfg.catalog_path.write_text('{}')
            raise KeyboardInterrupt
        self.assertFalse(cfg.catalog_path.parent.exists())
        self.assertFalse(self.root.exists())

    def test_parallel_overrides_keep_separate_credential_and_catalog(self):
        shared = state.load()
        saved = self.providers.read_bytes()
        with state.session('first') as first, state.session('second') as second:
            self.assertEqual([first.provider['key'], second.provider['key']], ['first', 'second'])
            self.assertEqual(first.root, second.root)
            self.assertEqual(len({first.catalog_path, second.catalog_path, shared.catalog_path}), 3)
            self.assertEqual(self.providers.read_bytes(), saved)
        self.assertFalse(first.catalog_path.parent.exists())
        self.assertFalse(second.catalog_path.parent.exists())
        self.assertEqual(self.providers.read_bytes(), saved)

    def test_only_default_session_persists_upgrade_of_retired_endpoint(self):
        state.load()
        expected = state._json(self.providers)
        expected['providers'].append({'id': 'other', 'key': 'unrelated'})
        legacy = json.loads(json.dumps(expected))
        legacy['providers'][0]['responses'] = 'https://routify-pub.alibaba-inc.com/protocol/openai/v1'
        self.providers.write_text(json.dumps(legacy))
        with state.session('temporary') as cfg:
            self.assertEqual(cfg.provider['responses'], expected['providers'][0]['responses'])
            self.assertEqual(state._json(self.providers), legacy)
        with state.session(None) as cfg:
            self.assertEqual(cfg.provider, expected['providers'][0])
        self.assertEqual(state._json(self.providers), expected)
        self.assertEqual(self.providers.stat().st_mode & 0o777, 0o600)

    def test_interrupt_before_publishing_resumes_original_settings(self):
        write = state._write

        def interrupt(path, data, **opts):
            if path.name == 'installation.json':
                raise OSError('interrupted write')
            write(path, data, **opts)

        with patch.object(state, '_write', interrupt), self.assertRaises(OSError):
            state.load()
        os.environ.pop('MODELROUTER_API_KEY')
        os.environ['CODEX_HOME'] = str(self.home / 'different')
        cfg = state.load()
        self.assertEqual(cfg.profile_path.parent, self.home / 'codex')
        self.assertEqual(cfg.provider['key'], 'saved-fixture')
        self.assertFalse((cfg.root / '.installation.pending.json').exists())

    def test_invalid_legacy_configs_fail_without_displaying_secrets(self):
        state.load()
        for data in ({'providers': [{'id': 'other', 'key': 'fixture'}]},
                     {'providers': [{'id': 'codex-upstream', 'responses': 'https://example.org:fixture'}]},
                     {'providers': [{'id': 'codex-upstream', 'responses': 'https://fixture@example.org'}]}):
            self.providers.write_text(json.dumps(data))
            with self.assertRaises(ValueError) as error, state.session('private'):
                self.fail('invalid provider was accepted')
            self.assertNotIn('fixture', str(error.exception))
            self.assertEqual(state._json(self.providers), data)

    def test_missing_key_cannot_create_a_default_account(self):
        os.environ.pop('MODELROUTER_API_KEY')
        with patch.object(state.sys.stdin, 'isatty', return_value=False), self.assertRaisesRegex(ValueError, '--key'):
            state.load()
        self.assertFalse(self.providers.exists())
        self.assertFalse(self.marker.exists())
