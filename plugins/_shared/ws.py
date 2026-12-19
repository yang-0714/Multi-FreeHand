"""Minimal stdlib WebSocket client for plugin listeners."""

from __future__ import annotations

import base64
import os
import socket
import ssl
import struct
import threading
from urllib.parse import urlparse


class WebSocket:
    def __init__(
        self,
        url: str,
        timeout: float = 30.0,
        *,
        headers: dict[str, str] | None = None,
        read_timeout: float | None = None,
    ) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in ("ws", "wss"):
            raise ValueError(f"unsupported WebSocket URL: {url}")
        host = parsed.hostname
        if not host:
            raise ValueError(f"invalid WebSocket URL: {url}")
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        raw = socket.create_connection((host, port), timeout=timeout)
        if parsed.scheme == "wss":
            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        self._socket = raw
        self._buffer = b""
        self._send_lock = threading.Lock()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        reserved = {
            "host",
            "upgrade",
            "connection",
            "sec-websocket-key",
            "sec-websocket-version",
        }
        for name, value in (headers or {}).items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("WebSocket headers must be strings")
            if name.lower() in reserved:
                continue
            lines.append(f"{name}: {value}")
        request = "\r\n".join(lines) + "\r\n\r\n"
        self._socket.sendall(request.encode("utf-8"))
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self._socket.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake failed")
            header += chunk
        head, _, rest = header.partition(b"\r\n\r\n")
        self._buffer = rest
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            first_line = head.split(b"\r\n", 1)[0].decode("utf-8", "replace")
            raise ConnectionError(f"WebSocket handshake rejected: {first_line}")
        # The timeout bounds connection/TLS/HTTP upgrade, not the lifetime of
        # a gateway listener. In particular QQ can be quiet for longer than
        # 30 seconds between application heartbeats. Leave idle reads blocking
        # unless the caller asks for a read timeout (short-lived protocol
        # clients such as Tieba IM); peer closure and the caller's lifecycle
        # still end the stream.
        self._socket.settimeout(read_timeout)

    def settimeout(self, timeout: float | None) -> None:
        self._socket.settimeout(timeout)

    def _read_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self._socket.recv(max(4096, size - len(self._buffer)))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            self._buffer += chunk
        value, self._buffer = self._buffer[:size], self._buffer[size:]
        return value

    def _frame(self, opcode: int, payload: bytes) -> bytes:
        mask = os.urandom(4)
        length = len(payload)
        first = bytes([0x80 | opcode])
        if length < 126:
            header = first + bytes([0x80 | length])
        elif length < 65536:
            header = first + bytes([0x80 | 126]) + struct.pack("!H", length)
        else:
            header = first + bytes([0x80 | 127]) + struct.pack("!Q", length)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return header + mask + masked

    def send_text(self, text: str) -> None:
        with self._send_lock:
            self._socket.sendall(self._frame(0x1, text.encode("utf-8")))

    def send_binary(self, data: bytes) -> None:
        with self._send_lock:
            self._socket.sendall(self._frame(0x2, bytes(data)))

    def _send_control(self, opcode: int, payload: bytes = b"") -> None:
        with self._send_lock:
            self._socket.sendall(self._frame(opcode, payload))

    def _recv_message(self) -> bytes:
        fragments: list[bytes] = []
        while True:
            head = self._read_exact(2)
            fin = bool(head[0] & 0x80)
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x9:
                self._send_control(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise ConnectionError("WebSocket closed by peer")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments)

    def recv_text(self) -> str:
        return self._recv_message().decode("utf-8")

    def recv_binary(self) -> bytes:
        return self._recv_message()

    def close(self) -> None:
        try:
            self._send_control(0x8)
        except OSError:
            pass
        try:
            self._socket.close()
        except OSError:
            pass
