"""Tieba private-message IM client: WebSocket transport, protobuf framing, RSA/AES encryption."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_PDIR = Path(__file__).resolve().parent
for _path in (str(_PDIR), str(_PDIR.parents[1])):
    if _path not in sys.path:
        sys.path.insert(0, _path)
from _shared import common as c  # noqa: E402
from _shared.ws import WebSocket  # noqa: E402
import tieba_client as tc  # noqa: E402

CLIENT_VERSION = "22.15.1.0"
IM_USER_AGENT = "aiotieba/4.9.0"
IM_HEADERS = {
    "User-Agent": IM_USER_AGENT,
    "Sec-WebSocket-Extensions": "im_version=2.3",
    "Accept-Encoding": "gzip",
}
CMD_INIT = 1001
CMD_GET_GROUP_MSG = 202003
CMD_SEND_MSG = 205001
CMD_SET_MSG_READED = 205006
PRIVATE_GROUP_TYPE = 6
MSG_TYPE_TEXT = 1
MSG_TYPE_READED = 22
MSG_TYPE_SYSTEM = 30
WS_FLAG_BASE = 0x08
WS_FLAG_GZIP = 0x40
WS_FLAG_ENCRYPT = 0x80
SECRET_KEY_LEN = 31
PBKDF2_SALT = b"\xa4\x0b\xc8\x34\xd6\x95\xf3\x13"
PBKDF2_ITERATIONS = 5
AES_KEY_LEN = 32
PUBLIC_KEY_DER = base64.b64decode(
    b"MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAwQpwBZxXJV/JVRF/uNfyMSdu7YWwRNLM8+2xbniGp2iIQHOikPpTYQjlQgMi1uvq1kZpJ32rHo3hkwjy2l0lFwr3u4Hk2Wk7vnsqYQjAlYlK0TCzjpmiI+OiPOUNVtbWHQiLiVqFtzvpvi4AU7C1iKGvc/4IS45WjHxeScHhnZZ7njS4S1UgNP/GflRIbzgbBhyZ9kEW5/OO5YfG1fy6r4KSlDJw4o/mw5XhftyIpL+5ZBVBC6E1EIiP/dd9AbK62VV1PByfPMHMixpxI3GM2qwcmFsXcCcgvUXJBa9k6zP8dDQ3csCM2QNT+CQAOxthjtp/TFWaD7MzOdsIYb3THwIDAQAB"
)


# ---- RSA (PKCS#1 v1.5) ------------------------------------------------------------------------------------------ #
def _der_read(data: bytes, pos: int) -> tuple[int, bytes, int]:
    if pos >= len(data):
        raise ValueError("truncated DER")
    tag = data[pos]
    pos += 1
    if pos >= len(data):
        raise ValueError("truncated DER")
    length = data[pos]
    pos += 1
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or pos + count > len(data):
            raise ValueError("invalid DER length")
        length = int.from_bytes(data[pos: pos + count], "big")
        pos += count
    if pos + length > len(data):
        raise ValueError("truncated DER")
    return tag, data[pos: pos + length], pos + length


def parse_public_key(der: bytes = PUBLIC_KEY_DER) -> tuple[int, int]:
    tag, body, _end = _der_read(der, 0)
    if tag != 0x30:
        raise ValueError("invalid DER public key")
    pos = 0
    tag, _algorithm, pos = _der_read(body, pos)
    if tag != 0x30:
        raise ValueError("invalid DER public key algorithm")
    tag, bitstring, _pos = _der_read(body, pos)
    if tag != 0x03 or not bitstring or bitstring[0] != 0:
        raise ValueError("invalid DER public key bit string")
    tag, rsa_body, _end = _der_read(bitstring[1:], 0)
    if tag != 0x30:
        raise ValueError("invalid DER RSA public key")
    pos = 0
    tag, modulus, pos = _der_read(rsa_body, pos)
    if tag != 0x02:
        raise ValueError("invalid DER RSA modulus")
    tag, exponent, _pos = _der_read(rsa_body, pos)
    if tag != 0x02:
        raise ValueError("invalid DER RSA exponent")
    return int.from_bytes(modulus, "big"), int.from_bytes(exponent, "big")


def rsa_encrypt(data: bytes, der: bytes = PUBLIC_KEY_DER) -> bytes:
    modulus, exponent = parse_public_key(der)
    size = (modulus.bit_length() + 7) // 8
    if not data or len(data) > size - 11:
        raise ValueError("RSA payload is too long")
    padding = os.urandom(size - len(data) - 3).replace(b"\x00", b"\x01")
    block = b"\x00\x02" + padding + b"\x00" + data
    encrypted = pow(int.from_bytes(block, "big"), exponent, modulus)
    return encrypted.to_bytes(size, "big")


# ---- AES-256-ECB through openssl -------------------------------------------------------------------------------- #
def _aes_ecb(data: bytes, key: bytes, *, decrypt: bool, timeout: float = 10.0) -> bytes:
    if len(key) != AES_KEY_LEN:
        raise ValueError("AES-256 key must be 32 bytes")
    cmd = ["openssl", "enc"]
    if decrypt:
        cmd.append("-d")
    cmd += ["-aes-256-ecb", "-K", key.hex()]
    try:
        proc = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise c.HttpError("openssl is required for Tieba private messages", rejected=False) from None
    except subprocess.TimeoutExpired:
        raise c.HttpError("Tieba IM encryption timed out", rejected=False) from None
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        message = f"Tieba IM {'decryption' if decrypt else 'encryption'} failed"
        if detail:
            message += f": {detail[-1]}"
        raise ValueError(message)
    return proc.stdout


def aes_encrypt(data: bytes, key: bytes) -> bytes:
    return _aes_ecb(data, key, decrypt=False)


def aes_decrypt(data: bytes, key: bytes) -> bytes:
    return _aes_ecb(data, key, decrypt=True)


def _new_ws_sec_key() -> bytes:
    return os.urandom(SECRET_KEY_LEN)


def derive_ws_key(secret_key: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", secret_key, PBKDF2_SALT, PBKDF2_ITERATIONS, AES_KEY_LEN)


# ---- frames ------------------------------------------------------------------------------------------------------ #
def pack_frame(
    payload: bytes,
    cmd: int,
    req_id: int,
    *,
    aes_key: bytes | None = None,
    encrypt: bool = True,
    compress: bool = False,
) -> bytes:
    flag = WS_FLAG_BASE
    data = payload
    if compress:
        flag |= WS_FLAG_GZIP
        data = gzip.compress(data, compresslevel=6, mtime=0)
    if encrypt:
        if aes_key is None:
            raise ValueError("aes_key is required for encrypted frames")
        flag |= WS_FLAG_ENCRYPT
        data = aes_encrypt(data, aes_key)
    return (
        bytes([flag])
        + int(cmd).to_bytes(4, "big")
        + int(req_id).to_bytes(4, "big")
        + data
    )


def unpack_frame(raw: bytes, aes_key: bytes | None = None) -> tuple[int, int, int, bytes]:
    if len(raw) < 9:
        raise ValueError("Tieba IM frame is too short")
    flag = raw[0]
    cmd = int.from_bytes(raw[1:5], "big")
    req_id = int.from_bytes(raw[5:9], "big")
    data = raw[9:]
    if flag & WS_FLAG_ENCRYPT:
        if aes_key is None:
            raise ValueError("Tieba IM frame is encrypted")
        data = aes_decrypt(data, aes_key)
    if flag & WS_FLAG_GZIP:
        data = gzip.decompress(data)
    return flag, cmd, req_id, data


# ---- protobuf messages ------------------------------------------------------------------------------------------- #
def encode_init_request(bduss: str, ws_sec_key: bytes, client_version: str = CLIENT_VERSION) -> bytes:
    device = json.dumps(
        {"_client_type": "2", "_client_version": client_version}, separators=(",", ":")
    )
    data = (
        tc.pb_str(1, bduss)
        + tc.pb_str(2, device)
        + tc.pb_str(3, rsa_encrypt(ws_sec_key))
    )
    return tc.pb_str(1, f"-|com.baidu.tieba{client_version}") + tc.pb_msg(2, data)


def encode_get_group_msg_request(group_id: int, last_msg_id: int, get_type: str = "1") -> bytes:
    group_mid = tc.pb_int(1, int(group_id)) + tc.pb_int(2, int(last_msg_id))
    data = tc.pb_msg(6, group_mid) + tc.pb_str(7, get_type)
    return tc.pb_msg(2, data)


def encode_send_msg_request(
    to_uid: int, content: str, record_id: int, msg_type: int = MSG_TYPE_TEXT
) -> bytes:
    data = (
        tc.pb_int(2, int(to_uid))
        + tc.pb_int(3, int(msg_type))
        + tc.pb_str(4, content)
        + tc.pb_int(6, int(record_id))
    )
    return tc.pb_msg(1, data)


def _signed(value: int) -> int:
    return value - (1 << 64) if value >= (1 << 63) else value


def _field_int(fields: list[dict[str, Any]], number: int, default: int = 0) -> int:
    for field in fields:
        if field["no"] == number and field.get("wire") == 0:
            return _signed(int(field["v"]))
    return default


def _field_bytes(fields: list[dict[str, Any]], number: int) -> bytes:
    for field in fields:
        if field["no"] == number and field.get("wire") == 2:
            return field.get("b") or b""
    return b""


def _field_text(fields: list[dict[str, Any]], number: int) -> str:
    return _field_bytes(fields, number).decode("utf-8", "replace")


def _parse_error(fields: list[dict[str, Any]]) -> tuple[int, str]:
    error = _field_bytes(fields, 1)
    if not error:
        return 0, ""
    inner = tc.pb_fields(error)
    return _field_int(inner, 1, 0), _field_text(inner, 2)


def _raise_server_error(prefix: str, errno: int, errmsg: str) -> None:
    message = f"{prefix}: {errno} {errmsg}".strip()
    raise c.HttpError(message, rejected=True)


def parse_init_response(buf: bytes) -> dict[str, Any]:
    top = tc.pb_fields(buf)
    errno, errmsg = _parse_error(top)
    if errno:
        _raise_server_error("Tieba IM login failed", errno, errmsg)
    data = _field_bytes(top, 2)
    groups: list[dict[str, int]] = []
    user = {"id": "", "name": "", "portrait": ""}
    user_id = 0
    available = 0
    for field in tc.pb_fields(data):
        number = field["no"]
        if number == 1 and field.get("wire") == 2:
            inner = tc.pb_fields(field["b"])
            groups.append(
                {
                    "groupId": _field_int(inner, 1, 0),
                    "groupType": _field_int(inner, 20, 0),
                    "lastMsgId": _field_int(inner, 21, 0),
                }
            )
        elif number == 2 and field.get("wire") == 2:
            inner = tc.pb_fields(field["b"])
            user_id = _field_int(inner, 1, 0)
            user = {
                "id": str(user_id) if user_id > 0 else "",
                "name": _field_text(inner, 2),
                "portrait": _field_text(inner, 4),
            }
        elif number == 6 and field.get("wire") == 0:
            available = _signed(int(field["v"]))
    if user_id <= 0 or available != user_id:
        _raise_server_error(
            "Tieba IM login failed",
            user_id,
            f"isUserAvailable={available}",
        )
    return {"user": user, "groups": groups}


def parse_group_msg_response(buf: bytes) -> list[dict[str, Any]]:
    top = tc.pb_fields(buf)
    errno, errmsg = _parse_error(top)
    if errno:
        _raise_server_error("Tieba IM private messages rejected", errno, errmsg)
    data = _field_bytes(top, 2)
    groups: list[dict[str, Any]] = []
    for field in tc.pb_fields(data):
        if field["no"] != 1 or field.get("wire") != 2:
            continue
        inner = tc.pb_fields(field["b"])
        group_id = 0
        group_type = 0
        messages: list[dict[str, Any]] = []
        for item in inner:
            if item["no"] == 1 and item.get("wire") == 2:
                info = tc.pb_fields(item["b"])
                group_id = _field_int(info, 1, 0)
                group_type = _field_int(info, 20, 0)
            elif item["no"] == 2 and item.get("wire") == 2:
                message = tc.pb_fields(item["b"])
                msg_id = _field_int(message, 1, 0)
                if msg_id <= 0:
                    continue
                sender_fields = tc.pb_fields(_field_bytes(message, 10))
                sender_id = _field_int(sender_fields, 1, 0)
                messages.append(
                    {
                        "id": str(msg_id),
                        "type": _field_int(message, 3, 0),
                        "text": _field_text(message, 5),
                        "time": _field_int(message, 8, 0),
                        "sender": {
                            "id": str(sender_id) if sender_id > 0 else "",
                            "name": _field_text(sender_fields, 2),
                            "portrait": _field_text(sender_fields, 4),
                        },
                    }
                )
        if group_id:
            groups.append(
                {"groupId": group_id, "groupType": group_type, "messages": messages}
            )
    return groups


def parse_send_response(buf: bytes) -> dict[str, int]:
    top = tc.pb_fields(buf)
    errno, errmsg = _parse_error(top)
    if errno:
        _raise_server_error("Tieba rejected private message", errno, errmsg)
    data = _field_bytes(top, 2)
    fields = tc.pb_fields(data)
    msg_id = _field_int(fields, 1, 0)
    group_id = _field_int(fields, 2, 0)
    record_id = _field_int(fields, 3, 0)
    to_uid = _field_int(fields, 4, 0)
    to_user_type = _field_int(fields, 5, 0)
    block_errno = 0
    block_errmsg = ""
    block = _field_bytes(fields, 6)
    if block:
        block_fields = tc.pb_fields(block)
        block_errno = _field_int(block_fields, 1, 0)
        block_errmsg = _field_text(block_fields, 2)
    if block_errno:
        _raise_server_error("Tieba rejected private message", block_errno, block_errmsg)
    if msg_id <= 0:
        raise c.HttpError("Tieba private message was not confirmed: missing msgId", rejected=False)
    return {
        "msgId": msg_id,
        "groupId": group_id,
        "recordId": record_id,
        "toUid": to_uid,
        "toUserType": to_user_type,
    }


# ---- IM session -------------------------------------------------------------------------------------------------- #
class TiebaImClient:
    """One-shot Tieba IM session: connect, initialize, pull/send private messages, close."""

    def __init__(self, client: tc.TiebaClient) -> None:
        self.client = client
        self.config = client.config if isinstance(client.config, dict) else {}
        self.url = tc.im_url(self.config)
        self.timeout_s = float(tc.request_timeout_s(self.config))
        self._ws: WebSocket | None = None
        self._aes_key = b""
        self._req_id = int(time.time())
        self._user = {"id": "", "name": "", "portrait": ""}
        self._groups: dict[int, dict[str, Any]] = {}
        self._priv_gid = 0

    @property
    def self_uid(self) -> str:
        return str(self._user.get("id") or "")

    @property
    def private_group_id(self) -> int:
        return self._priv_gid

    def __enter__(self) -> "TiebaImClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False

    def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def _next_req_id(self) -> int:
        self._req_id = (self._req_id + 1) & 0xFFFFFFFF
        if self._req_id == 0:
            self._req_id = 1
        return self._req_id

    def connect(self) -> dict[str, Any]:
        if self._ws is not None:
            return {"user": self._user, "groups": list(self._groups.values())}
        bduss = self.client.bduss()
        try:
            ws = WebSocket(
                self.url,
                timeout=self.timeout_s,
                headers=dict(IM_HEADERS),
                read_timeout=self.timeout_s,
            )
        except (OSError, TimeoutError, ConnectionError, ValueError) as exc:
            raise c.HttpError(
                f"Tieba IM connection failed: {exc.__class__.__name__}: {exc}",
                rejected=False,
            ) from None
        self._ws = ws
        try:
            secret = _new_ws_sec_key()
            self._aes_key = derive_ws_key(secret)
            payload = encode_init_request(bduss, secret)
            response = self._request(CMD_INIT, payload, encrypt=False)
            info = parse_init_response(response)
        except Exception:
            self.close()
            raise
        self._user = info["user"]
        self._groups = {group["groupId"]: group for group in info["groups"]}
        self._priv_gid = next(
            (
                group["groupId"]
                for group in info["groups"]
                if group.get("groupType") == PRIVATE_GROUP_TYPE and group.get("groupId")
            ),
            0,
        )
        return info

    def _request(
        self, cmd: int, payload: bytes, *, encrypt: bool = True, compress: bool = False
    ) -> bytes:
        ws = self._ws
        if ws is None:
            raise c.HttpError("Tieba IM is not connected", rejected=False)
        req_id = self._next_req_id()
        try:
            frame = pack_frame(
                payload,
                cmd,
                req_id,
                aes_key=self._aes_key,
                encrypt=encrypt,
                compress=compress,
            )
        except Exception as exc:  # noqa: BLE001
            raise c.HttpError(f"Tieba IM request encoding failed: {exc}", rejected=False) from None
        deadline = time.monotonic() + self.timeout_s
        try:
            ws.send_binary(frame)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Tieba IM read timed out")
                if hasattr(ws, "settimeout"):
                    ws.settimeout(remaining)
                raw = ws.recv_binary()
                try:
                    _flag, _cmd, resp_id, data = unpack_frame(raw, self._aes_key)
                except Exception as exc:  # noqa: BLE001
                    raise c.HttpError(
                        f"Tieba IM response decoding failed: {exc}", rejected=False
                    ) from None
                if resp_id == req_id:
                    return data
        except c.HttpError as exc:
            if not exc.rejected:
                self.close()
            raise
        except (TimeoutError, OSError, ConnectionError) as exc:
            self.close()
            raise c.HttpError(
                f"Tieba IM request failed: {exc.__class__.__name__}: {exc}",
                rejected=False,
            ) from None

    def _ensure_connected(self) -> None:
        if self._ws is None:
            self.connect()

    def pull_messages(self, last_msg_id: int = 1) -> list[dict[str, Any]]:
        self._ensure_connected()
        if not self._priv_gid:
            return []
        after = max(1, int(last_msg_id))
        payload = encode_get_group_msg_request(self._priv_gid, after)
        response = self._request(CMD_GET_GROUP_MSG, payload, encrypt=True)
        groups = parse_group_msg_response(response)
        collected: dict[int, dict[str, Any]] = {}
        for group in groups:
            if group["groupId"] != self._priv_gid:
                continue
            for message in group["messages"]:
                msg_id = tc.to_int(message.get("id"), 0)
                if msg_id > after and msg_id not in collected:
                    collected[msg_id] = message
        return [collected[msg_id] for msg_id in sorted(collected)]

    def send_message(self, uid: Any, text: str) -> dict[str, Any]:
        uid_text = str(uid).strip()
        if not uid_text.isdigit() or int(uid_text) <= 0:
            raise ValueError("uid must be a positive integer")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text is required")
        self._ensure_connected()
        record_id = max(1, int(time.time() * 1_000_000))
        payload = encode_send_msg_request(int(uid_text), text, record_id)
        response = self._request(CMD_SEND_MSG, payload, encrypt=True)
        result = parse_send_response(response)
        if result["groupId"] and result["toUserType"] == 0:
            self._priv_gid = result["groupId"]
        return {
            "messageId": str(result["msgId"]),
            "msgId": result["msgId"],
            "groupId": result["groupId"],
            "recordId": result["recordId"],
            "toUid": str(result["toUid"]) if result["toUid"] > 0 else uid_text,
            "toUserType": result["toUserType"],
            "channel": "im",
        }
