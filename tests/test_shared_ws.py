"""Offline regressions for persistent WebSocket listeners (no platform traffic)."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
PLUGINS = Path(os.environ.get('MULTI_FREEHAND_TEST_PLUGINS', REPO / 'plugins'))
spec = importlib.util.spec_from_file_location('shared_ws_tested', PLUGINS / '_shared/ws.py')
assert spec and spec.loader
ws_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ws_module)
WebSocket = ws_module.WebSocket
UPGRADE = b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n'


class WebSocketTimeoutTests(unittest.TestCase):
    def test_upgrade_timeout_only_and_buffered_first_frame(self):
        raw = Mock()
        raw.recv.return_value = UPGRADE + b'\x81\x05hello'
        with patch.object(ws_module.socket, 'create_connection', return_value=raw) as connect:
            ws = WebSocket('ws://example.invalid/gateway?x=1', timeout=0.25)
        connect.assert_called_once_with(('example.invalid', 80), timeout=0.25)
        raw.settimeout.assert_called_once_with(None)
        self.assertEqual(ws.recv_text(), 'hello')
        self.assertEqual(raw.recv.call_count, 1)
        ws.close()

    def test_tls_socket_also_clears_inherited_timeout(self):
        raw, tls, context = Mock(), Mock(), Mock()
        tls.recv.return_value = UPGRADE
        context.wrap_socket.return_value = tls
        with patch.object(ws_module.socket, 'create_connection', return_value=raw), \
             patch.object(ws_module.ssl, 'create_default_context', return_value=context):
            ws = WebSocket('wss://example.invalid/gateway')
        context.wrap_socket.assert_called_once_with(raw, server_hostname='example.invalid')
        tls.settimeout.assert_called_once_with(None)
        raw.settimeout.assert_not_called()
        ws.close()

    def test_custom_headers_read_timeout_and_binary_frames(self):
        raw = Mock()
        raw.recv.return_value = UPGRADE + b'\x82\x05hello'
        with patch.object(ws_module.socket, 'create_connection', return_value=raw) as connect, \
             patch.object(ws_module.os, 'urandom', side_effect=lambda size: b'\x01' * size):
            ws = WebSocket(
                'ws://im.example:8000',
                timeout=2.0,
                headers={
                    'User-Agent': 'aiotieba/4.9.0',
                    'Sec-WebSocket-Extensions': 'im_version=2.3',
                    'Connection': 'ignored',
                },
                read_timeout=5.0,
            )
        connect.assert_called_once_with(('im.example', 8000), timeout=2.0)
        raw.settimeout.assert_called_once_with(5.0)
        request = raw.sendall.call_args.args[0].decode('utf-8')
        self.assertIn('User-Agent: aiotieba/4.9.0\r\n', request)
        self.assertIn('Sec-WebSocket-Extensions: im_version=2.3\r\n', request)
        self.assertEqual(request.lower().count('connection:'), 1)
        self.assertEqual(ws.recv_binary(), b'hello')
        ws.settimeout(1.5)
        raw.settimeout.assert_called_with(1.5)
        ws.send_binary(b'\x00\x01')
        sent_frame = raw.sendall.call_args.args[0]
        self.assertEqual(sent_frame[0], 0x82)
        ws.close()

    def test_handshake_is_still_bounded(self):
        raw = Mock()
        raw.recv.side_effect = TimeoutError('handshake stalled')
        with patch.object(ws_module.socket, 'create_connection', return_value=raw):
            with self.assertRaises(TimeoutError):
                WebSocket('ws://example.invalid', timeout=0.1)
        raw.settimeout.assert_not_called()

    def test_rejected_upgrade_does_not_become_persistent(self):
        raw = Mock()
        raw.recv.return_value = b'HTTP/1.1 403 Forbidden\r\n\r\n'
        with patch.object(ws_module.socket, 'create_connection', return_value=raw):
            with self.assertRaisesRegex(ConnectionError, '403 Forbidden'):
                WebSocket('ws://example.invalid')
        raw.settimeout.assert_not_called()

    def test_idle_read_survives_connection_timeout_and_keeps_fragments(self):
        # Loopback only: silence exceeds the connection timeout, followed by a
        # fragmented message with an interleaved ping, like a quiet gateway.
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        server.settimeout(3)
        errors = []

        def serve():
            try:
                peer, _ = server.accept()
                with peer:
                    peer.settimeout(3)
                    request = b''
                    while b'\r\n\r\n' not in request:
                        request += peer.recv(4096)
                    peer.sendall(UPGRADE)
                    time.sleep(0.45)  # > 0.15s constructor timeout
                    peer.sendall(b'\x01\x02he' + b'\x89\x01p' + b'\x80\x03llo')
                    peer.recv(4096)  # consume the client's masked pong
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        ws = None
        try:
            ws = WebSocket(f'ws://127.0.0.1:{server.getsockname()[1]}', timeout=0.15)
            self.assertEqual(ws.recv_text(), 'hello')
            self.assertIsNone(ws._socket.gettimeout())
        finally:
            if ws is not None:
                ws.close()
            thread.join(timeout=4)
            server.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
