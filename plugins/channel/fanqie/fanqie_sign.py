"""Request signing for the official Fanqie app read-only endpoints.

Ported from the MIT-licensed sign.mjs in fysh1010/mcp-server-fanqie, which itself ports
https://github.com/tr4cex/TikTok-Encryption (argus.py, ladon.py, lib/Simon.py).
"""
from __future__ import annotations

import base64
import hashlib
import os
import random
import struct
import time
import urllib.parse

_MASK64 = (1 << 64) - 1
_SIGN_KEY = bytes.fromhex("ac1adaae95a7af94a5114ab3b3a97dd80050aa0a39314c40528caec95256c28c")
_AES_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _rol32(value: int, shift: int) -> int:
    shift &= 31
    if shift == 0:
        return value & 0xFFFFFFFF
    return ((value << shift) | (value >> (32 - shift))) & 0xFFFFFFFF


def _sm3(data: bytes) -> bytes:
    """Pure-Python SM3 (GB/T 32905) digest."""
    t = [0x79CC4519 if j < 16 else 0x7A879D8A for j in range(64)]
    msg = bytearray(data)
    bit_len = len(msg) * 8
    msg.append(0x80)
    msg.extend(b"\x00" * ((56 - len(msg)) % 64))
    msg.extend(struct.pack(">Q", bit_len))
    v = [0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
         0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E]
    for offset in range(0, len(msg), 64):
        w = [struct.unpack(">I", msg[offset + i * 4:offset + i * 4 + 4])[0] for i in range(16)]
        for i in range(16, 68):
            x = w[i - 16] ^ w[i - 9] ^ _rol32(w[i - 3], 15)
            p1 = x ^ _rol32(x, 15) ^ _rol32(x, 23)
            w.append((p1 ^ _rol32(w[i - 13], 7) ^ w[i - 6]) & 0xFFFFFFFF)
        w1 = [(w[i] ^ w[i + 4]) & 0xFFFFFFFF for i in range(64)]
        a, b, c, d, e, f, g, h = v
        for j in range(64):
            ss1 = _rol32((_rol32(a, 12) + e + _rol32(t[j], j)) & 0xFFFFFFFF, 7)
            ss2 = (ss1 ^ _rol32(a, 12)) & 0xFFFFFFFF
            ff = (a ^ b ^ c) if j < 16 else ((a & b) | (a & c) | (b & c))
            gg = (e ^ f ^ g) if j < 16 else ((e & f) | ((~e & 0xFFFFFFFF) & g))
            tt1 = (ff + d + ss2 + w1[j]) & 0xFFFFFFFF
            tt2 = (gg + h + ss1 + w[j]) & 0xFFFFFFFF
            d, c, b, a = c, _rol32(b, 9), a, tt1
            h, g, f, e = g, _rol32(f, 19), e, (tt2 ^ _rol32(tt2, 9) ^ _rol32(tt2, 17)) & 0xFFFFFFFF
        v = [(x ^ y) & 0xFFFFFFFF for x, y in zip((a, b, c, d, e, f, g, h), v)]
    return b"".join(struct.pack(">I", x) for x in v)


def _left(value: int, bits: int) -> int:
    return ((value << bits) | (value >> (64 - bits))) & _MASK64


def _right(value: int, bits: int) -> int:
    return _left(value, 64 - bits)


def _padded(data: bytes) -> bytes:
    n = 16 - len(data) % 16
    return data + bytes([n]) * n


def _words(data: bytes) -> list[int]:
    return list(struct.unpack("<" + "Q" * (len(data) // 8), data))


def _pack_words(values: list[int]) -> bytes:
    return struct.pack("<" + "Q" * len(values), *(value & _MASK64 for value in values))


def _varint(value: int) -> bytes:
    n = int(value) & 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = n & 127
        n >>= 7
        out.append(byte | (128 if n else 0))
        if not n:
            return bytes(out)


def _protobuf(fields: dict[int, object]) -> bytes:
    parts: list[bytes] = []
    for tag in sorted(fields):
        value = fields[tag]
        if isinstance(value, int):
            parts.append(_varint(int(tag) * 8))
            parts.append(_varint(value))
        else:
            raw = value if isinstance(value, bytes) else (
                str(value).encode("utf-8") if isinstance(value, str) else _protobuf(value)
            )
            parts.append(_varint(int(tag) * 8 + 2))
            parts.append(_varint(len(raw)))
            parts.append(raw)
    return b"".join(parts)


def _simon(data: bytes, key: bytes) -> bytes:
    round_keys = _words(key)
    while len(round_keys) < 72:
        i = len(round_keys)
        t = _right(round_keys[i - 1], 3) ^ round_keys[i - 3]
        bit = (0x3DC94C3A046D678B >> ((i - 4) % 62)) & 1
        round_keys.append((~round_keys[i - 4] ^ t ^ _right(t, 1) ^ bit ^ 3) & _MASK64)
    out = bytearray()
    for offset in range(0, len(data), 16):
        a, b = _words(data[offset:offset + 16])
        for k in round_keys:
            a, b = b, (a ^ (_left(b, 1) & _left(b, 8)) ^ _left(b, 2) ^ k) & _MASK64
        out.extend(_pack_words([a, b]))
    return bytes(out)


def _ladon(seconds: int, nonce: bytes) -> str:
    digest = hashlib.md5(nonce + b"1967").hexdigest().encode("ascii")
    words = _words(digest)
    first, tail = words[0], words[1:]
    rounds = [first]
    for i in range(33):
        nxt = ((_right(tail[i], 8) + rounds[i]) & _MASK64) ^ i
        tail.append(nxt)
        rounds.append((nxt ^ _left(rounds[i], 3)) & _MASK64)
    inp = _padded(f"{seconds}-1611921764-1967".encode("ascii"))
    blocks = bytearray()
    for offset in range(0, len(inp), 16):
        a, b = _words(inp[offset:offset + 16])
        for k in rounds:
            b = ((_right(b, 8) + a) & _MASK64) ^ k
            a = _left(a, 3) ^ b
        blocks.extend(_pack_words([a, b]))
    return base64.b64encode(nonce + bytes(blocks)).decode("ascii")


def _xtime(value: int) -> int:
    value <<= 1
    return (value ^ 0x1B) & 0xFF if value & 0x100 else value


def _mix_columns(state: list[int]) -> None:
    for col in range(4):
        i = col * 4
        a0, a1, a2, a3 = state[i:i + 4]
        total = a0 ^ a1 ^ a2 ^ a3
        state[i] = a0 ^ total ^ _xtime(a0 ^ a1)
        state[i + 1] = a1 ^ total ^ _xtime(a1 ^ a2)
        state[i + 2] = a2 ^ total ^ _xtime(a2 ^ a3)
        state[i + 3] = a3 ^ total ^ _xtime(a3 ^ a0)


def _key_expansion(key: bytes) -> list[bytes]:
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(words[i - 1])
        if i % 4 == 0:
            temp = [_AES_SBOX[temp[1]] ^ _RCON[i // 4 - 1], _AES_SBOX[temp[2]],
                    _AES_SBOX[temp[3]], _AES_SBOX[temp[0]]]
        words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
    return [bytes(sum(words[r * 4:r * 4 + 4], [])) for r in range(11)]


def _aes_encrypt_block(block: bytes, round_keys: list[bytes]) -> bytes:
    state = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 11):
        state = [_AES_SBOX[b] for b in state]
        state = [state[(i % 4) + 4 * (((i // 4) + (i % 4)) % 4)] for i in range(16)]
        if rnd != 10:
            _mix_columns(state)
        state = [state[i] ^ round_keys[rnd][i] for i in range(16)]
    return bytes(state)


def _aes_cbc_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    round_keys = _key_expansion(key)
    padded = _padded(data)
    out = bytearray()
    prev = iv
    for offset in range(0, len(padded), 16):
        block = bytes(a ^ b for a, b in zip(padded[offset:offset + 16], prev))
        prev = _aes_encrypt_block(block, round_keys)
        out.extend(prev)
    return bytes(out)


def _argus(query: str, body: bytes, seconds: int, random_value: int) -> str:
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    device_id = (params.get("device_id") or [""])[0]
    version_name = (params.get("version_name") or [""])[0]
    pb = _protobuf({
        1: 0x20200929 * 2, 2: 2, 3: random_value, 4: "1967", 5: device_id,
        6: "1611921764", 7: version_name, 8: "v04.04.05-ov-android", 9: 134744640,
        10: bytes(8), 11: 0, 12: seconds * 2,
        13: _sm3(hashlib.md5(body).digest() if body else bytes(16))[:6],
        14: _sm3(query.encode("utf-8") if query else bytes(16))[:6],
        15: {1: 1, 2: 1, 3: 1, 7: 3348294860}, 16: "", 20: "none", 21: 738,
        23: {1: "NX551J", 2: 8196, 4: 2162219008}, 25: 2,
    })
    key = _sm3(_SIGN_KEY + bytes.fromhex("f281616f") + _SIGN_KEY)
    scrambled = bytearray(bytes.fromhex("f2f7fcfff2f7fcff") + _simon(_padded(pb), key))
    for i in range(8, len(scrambled)):
        scrambled[i] ^= scrambled[i % 8]
    scrambled.reverse()
    inp = bytes.fromhex("a66ead9f7701d00c18") + bytes(scrambled) + b"ao"
    cipher = _aes_cbc_encrypt(
        inp,
        hashlib.md5(_SIGN_KEY[:16]).digest(),
        hashlib.md5(_SIGN_KEY[16:]).digest(),
    )
    return base64.b64encode(bytes.fromhex("f281") + cipher).decode("ascii")


def sign_request(
    url: str,
    body: str | bytes = "",
    *,
    now: int | None = None,
    nonce: bytes | None = None,
    random_value: int | None = None,
) -> dict[str, str]:
    """Return upstream request headers for an official app endpoint."""
    raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    timestamp = int(time.time() * 1000) if now is None else int(now)
    seconds = timestamp // 1000
    nonce_bytes = os.urandom(4) if nonce is None else bytes(nonce)
    rnd = random.randrange(0x7FFFFFFF) if random_value is None else int(random_value)
    headers = {
        "x-argus": _argus(urllib.parse.urlsplit(url).query, raw, seconds, rnd),
        "x-ladon": _ladon(seconds, nonce_bytes),
        "x-khronos": str(seconds),
        "x-ss-req-ticket": str(timestamp),
    }
    if raw:
        headers["X-SS-STUB"] = hashlib.md5(raw).hexdigest()
    return headers
