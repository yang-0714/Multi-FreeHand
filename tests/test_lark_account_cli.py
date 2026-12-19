"""Ensure outbound CLI actions select the same configured account as inbound events."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('lark_account_cli', REPO / 'plugins/external/lark/auth.py')
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LarkAccountCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        (self.home / 'states/chat-lark-default').mkdir(parents=True)
        (self.home / 'plugins/external/lark/state').mkdir(parents=True)
        (self.home / 'states/chat-lark-default/record.json').write_text(json.dumps(
            {'channel': 'lark', 'account': 'default'}))
        (self.home / 'plugins/external/lark/state/config.json').write_text(json.dumps({'accounts': {
            'default': {'cli': ['/configured/lark-cli'], 'cliEnv': {'HOME': '/account/home', 'TEST_APP': 'correct'}},
            'other': {'cli': ['lark-cli'], 'cliEnv': {'TEST_APP': 'other'}}}}))
        credentials = self.home / 'plugins/external/lark/state/accounts'
        credentials.mkdir(parents=True)
        (credentials / 'default.json').write_text(json.dumps({'appId': 'cli_default', 'appSecret': 'secret-default'}))
        (credentials / 'other.json').write_text(json.dumps({'appId': 'cli_other', 'appSecret': 'secret-other'}))
        self.env = {'MULTI_FREEHAND_HOME': str(self.home), 'HOME': '/global/home',
                    'MULTI_FREEHAND_AGENT': 'agent:chat-lark-default'}
        store = patch.object(launcher, 'ensure_lark_cli_store', return_value=(Path('/store/config'), Path('/store/home')))
        self.ensure_store = store.start()
        self.addCleanup(store.stop)

    def test_chat_bash_uses_account_environment(self):
        before = dict(self.env)
        command, env = launcher.account_command(self.env)
        self.assertEqual(command, ['/configured/lark-cli'])
        self.assertEqual(env['HOME'], '/store/home')
        self.assertEqual(env['LARKSUITE_CLI_CONFIG_DIR'], '/store/config')
        self.assertEqual(env['LARK_CHANNEL'], '1')
        self.assertEqual(env['TEST_APP'], 'correct')
        self.assertNotIn('LARKSUITE_CLI_APP_ID', env)
        self.assertNotIn('LARKSUITE_CLI_APP_SECRET', env)
        self.assertEqual(self.ensure_store.call_args.args[1:], (
            'default', ['/configured/lark-cli'], {'HOME': '/account/home', 'TEST_APP': 'correct'},
            'cli_default', 'secret-default',
        ))
        self.assertEqual(self.env, before)

    def test_channel_target_account_takes_precedence(self):
        command, env = launcher.account_command({**self.env, 'MULTI_FREEHAND_CHANNEL': 'lark',
                                                 'MULTI_FREEHAND_ACCOUNT': 'other'})
        self.assertEqual(env['TEST_APP'], 'other')
        self.assertEqual(env['HOME'], '/store/home')
        self.assertEqual(env['LARKSUITE_CLI_CONFIG_DIR'], '/store/config')
        self.assertNotIn('LARKSUITE_CLI_APP_ID', env)
        self.assertNotIn('LARKSUITE_CLI_APP_SECRET', env)
        self.assertEqual(self.ensure_store.call_args.args[4:], ('cli_other', 'secret-other'))
        self.assertEqual(command, [launcher.REAL_CLI])

    def test_explicit_channel_account_selects_target_account(self):
        command, env = launcher.account_command({'MULTI_FREEHAND_HOME': str(self.home),
            'MULTI_FREEHAND_AGENT': 'agent:chat-elsewhere', 'MULTI_FREEHAND_CHANNEL': 'lark',
            'MULTI_FREEHAND_ACCOUNT': 'default'})
        self.assertEqual(command, ['/configured/lark-cli'])
        self.assertEqual(env['TEST_APP'], 'correct')
        self.assertEqual(env['HOME'], '/store/home')
        self.assertEqual(self.ensure_store.call_args.args[4:], ('cli_default', 'secret-default'))

    def test_missing_credential_refuses_global_fallback(self):
        (self.home / 'plugins/external/lark/state/accounts/other.json').unlink()
        with self.assertRaises(ValueError):
            launcher.account_command({**self.env, 'MULTI_FREEHAND_CHANNEL': 'lark',
                                      'MULTI_FREEHAND_ACCOUNT': 'other'})

    def test_non_lark_agent_retains_global_cli(self):
        command, env = launcher.account_command({'MULTI_FREEHAND_HOME': str(self.home),
                                                'MULTI_FREEHAND_AGENT': 'agent:chat-elsewhere'})
        self.assertEqual(command, [launcher.REAL_CLI])
        self.assertNotIn('TEST_APP', env)

    def test_missing_account_refuses_global_fallback(self):
        with self.assertRaises(ValueError):
            launcher.account_command({**self.env, 'MULTI_FREEHAND_CHANNEL': 'lark',
                                      'MULTI_FREEHAND_ACCOUNT': 'missing'})

    def test_invalid_account_refuses_global_fallback(self):
        with self.assertRaises(ValueError):
            launcher.account_command({**self.env, 'MULTI_FREEHAND_CHANNEL': 'lark',
                                      'MULTI_FREEHAND_ACCOUNT': '../other'})

    def test_no_runtime_home_retains_global_cli(self):
        command, env = launcher.account_command({})
        self.assertEqual(command, [launcher.REAL_CLI])
        self.assertEqual(env, {})


class LarkCliStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.bind_log = self.root / 'bind.jsonl'
        self.script = self.root / 'fake-lark-cli.py'
        self.script.write_text(
            'import json, os, pathlib, sys\n'
            'if sys.argv[1:3] != ["config", "bind"]:\n'
            '    sys.exit(2)\n'
            'config_path = os.environ["LARK_CHANNEL_CONFIG"]\n'
            'payload = json.loads(pathlib.Path(config_path).read_text())\n'
            'app = payload["accounts"]["app"]\n'
            'assert app["id"] and app["secret"] and app["brand"] == "feishu"\n'
            'record = {\n'
            '    "argv": sys.argv[1:],\n'
            '    "home": os.environ.get("HOME"),\n'
            '    "config_dir": os.environ.get("LARKSUITE_CLI_CONFIG_DIR"),\n'
            '    "channel": os.environ.get("LARK_CHANNEL"),\n'
            '    "config_file_exists": pathlib.Path(config_path).is_file(),\n'
            '    "app_id_env": os.environ.get("LARKSUITE_CLI_APP_ID"),\n'
            '    "app_secret_env": os.environ.get("LARKSUITE_CLI_APP_SECRET"),\n'
            '    "agent_env": os.environ.get("MULTI_FREEHAND_AGENT"),\n'
            '    "app_id": app["id"],\n'
            '}\n'
            'with open(os.environ["BIND_LOG"], "a", encoding="utf-8") as handle:\n'
            '    handle.write(json.dumps(record) + "\\n")\n'
            'target = pathlib.Path(os.environ["LARKSUITE_CLI_CONFIG_DIR"]) / "lark-channel"\n'
            'target.mkdir(parents=True, exist_ok=True)\n'
            'with (target / "config.json").open("w", encoding="utf-8") as handle:\n'
            '    handle.write(json.dumps({"apps": [{"appId": app["id"]}]}))\n',
            encoding='utf-8',
        )

    def _bind(self, app_id, secret):
        cli_env = {
            'BIND_LOG': str(self.bind_log),
            'HOME': '/wrong/home',
            'LARK_CHANNEL_CONFIG': '/wrong/config.json',
            'LARKSUITE_CLI_APP_ID': 'wrong-app',
            'LARKSUITE_CLI_APP_SECRET': 'wrong-secret',
            'LARK_CHANNEL': '0',
            'MULTI_FREEHAND_AGENT': 'agent:chat-lark-default',
        }
        return launcher.ensure_lark_cli_store(
            self.home, 'default', [sys.executable, str(self.script)], cli_env, app_id, secret
        )

    def test_bind_runs_once_and_again_after_secret_changes(self):
        config_dir, home_dir = self._bind('cli_one', 'secret-one')
        base = self.home / "plugins" / "external" / "lark" / "state" / 'cli' / 'default'
        self.assertTrue(config_dir.is_symlink())
        self.assertEqual(config_dir.resolve(), (base / 'config').resolve())
        self.assertLessEqual(
            len(str(config_dir / 'lark-channel' / 'events' / 'cli_1234567890123456' / 'bus.sock').encode('utf-8')),
            104,
        )
        self.assertEqual(home_dir, base / 'home')
        self.assertTrue((base / 'config' / 'lark-channel' / 'config.json').is_file())
        self.assertFalse((base / 'channel.json').exists())
        records = [json.loads(line) for line in self.bind_log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['argv'], ['config', 'bind', '--source', 'lark-channel', '--identity', 'bot-only'])
        self.assertEqual(records[0]['home'], str(home_dir))
        self.assertEqual(records[0]['config_dir'], str(config_dir))
        self.assertEqual(records[0]['channel'], '1')
        self.assertTrue(records[0]['config_file_exists'])
        self.assertIsNone(records[0]['app_id_env'])
        self.assertIsNone(records[0]['app_secret_env'])
        self.assertIsNone(records[0]['agent_env'])
        self.assertEqual(records[0]['app_id'], 'cli_one')
        self.assertEqual((base / 'bound.json').stat().st_mode & 0o777, 0o600)

        self._bind('cli_one', 'secret-one')
        self.assertEqual(len(self.bind_log.read_text(encoding='utf-8').splitlines()), 1)

        config_dir.unlink()
        recreated, _ = self._bind('cli_one', 'secret-one')
        self.assertEqual(recreated, config_dir)
        self.assertTrue(config_dir.is_symlink())

        config_dir, home_dir = self._bind('cli_one', 'secret-two')
        records = [json.loads(line) for line in self.bind_log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(config_dir, recreated)
        self.assertTrue(config_dir.is_symlink())
        self.assertEqual(config_dir.resolve(), (base / 'config').resolve())


if __name__ == '__main__':
    unittest.main()
