import json
import socket
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from multi_freehand.runtime import viewer, plugins, plugin_registry
from multi_freehand.runtime.instance import RuntimeController


class BackendRoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        local, remote = [Path(tmp.name) / key for key in ('local', 'remote')]
        local.mkdir()
        remote.mkdir()
        self.local = local
        plugins.install_bundled(local)
        self.server = self.serve(local)
        with socket.socket() as port:
            port.bind(('127.0.0.1', 0))
            self.runtime = RuntimeController(remote, port.getsockname()[1])
        self.addCleanup(self.runtime.close)
        self.upstream = self.serve(remote, router=self.runtime, instance=self.runtime, management_only=True)
        self.fixture = local / 'plugins/backend/fixture'
        self.fixture.mkdir(parents=True)
        (self.fixture / 'plugin.json').write_text(json.dumps(dict(kind='backend', cli=['true'],
            enabled=False, backend='transport.py', storage='../../_shared/storage.py')))
        (self.fixture / 'transport.py').write_text(
            'import json, urllib.request\n'
            'def request(config, method, path, body):\n'
            '    r=urllib.request.Request(config["url"]+path, method=method, '
            'data=json.dumps(body).encode() if body is not None else None)\n'
            '    with urllib.request.urlopen(r) as f: return json.load(f)\n')
        plugin_registry.set_plugin_config(local, 'fixture', {'url': self.upstream})

    def serve(self, home, **kwargs):
        server = viewer.start_viewer(home, 0, **kwargs)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def api(self, path, method='GET', data=None, target=None):
        req = Request(self.server + path, method=method,
                      data=json.dumps(data).encode() if data is not None else None,
                      headers={'X-MFH-Target': target} if target else {})
        with urlopen(req) as f:
            return json.load(f)

    def test_select_reads_and_writes_remote_rejects_stale_actions(self):
        local = self.api('/api/backends')['target']
        self.api('/api/backends/fixture/enabled', 'PUT', {'enabled': True}, local)
        target = self.api('/api/backends')['target']
        self.assertNotEqual(local, target)
        self.api('/api/conversations', 'POST', {'title': 'remote only'}, target)
        self.assertIn('remote only', str(self.api('/api/workbench')['conversations']))
        with self.assertRaises(HTTPError) as stale:
            self.api('/api/conversations', 'POST', {'title': 'stale'}, local)
        self.assertEqual(stale.exception.code, 409)
        self.api('/api/backends/fixture/enabled', 'PUT', {'enabled': False}, target)
        self.assertEqual(self.api('/api/workbench')['conversations'], [])
        self.assertNotEqual(local, self.api('/api/backends')['target'])

    def test_disconnect_preserves_local_controls_and_media(self):
        self.upstream_offline()
        before = self.api('/api/backends')['target']
        self.api('/api/backends/fixture/enabled', 'PUT', {'enabled': True}, before)
        with self.assertRaises(HTTPError) as offline:
            self.api('/api/pet/status')
        self.assertEqual(offline.exception.code, 502)
        self.assertTrue(self.api('/api/pet/actions'))
        self.assertEqual(self.api('/api/backends')['active'], 'fixture')

    def test_conflict_does_not_change_selection(self):
        target = self.api('/api/backends')['target']
        self.api('/api/backends/fixture/enabled', 'PUT', {'enabled': True}, target)
        current = self.api('/api/backends')['target']
        with self.assertRaises(HTTPError):
            self.api('/api/backends/abox/enabled', 'PUT', {'enabled': True}, current)
        self.assertEqual(self.api('/api/backends')['target'], current)

    def test_start_stop_apply_only_to_remote_and_switch_leaves_it_running(self):
        def select(enabled):
            self.api('/api/backends/fixture/enabled', 'PUT', {'enabled': enabled},
                     self.api('/api/backends')['target'])
            return self.api('/api/backends')['target']
        target = select(True)
        self.assertEqual(self.api('/api/pet/status')['state'], 'stopped')
        self.api('/api/instance/start', 'POST', {}, target)
        select(False)
        self.assertEqual(self.runtime.status(), 'running')
        self.assertEqual(self.api('/api/pet/status')['state'], 'stopped')
        target = select(True)
        self.api('/api/instance/stop', 'POST', {}, target)
        self.assertEqual(self.runtime.status(), 'stopped')

    def upstream_offline(self):
        plugin_registry.set_plugin_config(self.local, 'fixture', {'url': 'http://127.0.0.1:0'})
