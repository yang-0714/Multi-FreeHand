"""Bounded, content-free observations from a channel worker's actual reply callback.

This is not an outbound queue, an idempotency mechanism, or a delivery ledger.
Only positive evidence with a native message ID is stored; absence is unknown.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from pathlib import Path

CHANNELS = frozenset(('lark', 'bili', 'qq', 'tieba'))
TTL_MS = 24 * 3600 * 1000
MAX_ENTRIES = 128
MAX_BYTES = 32 * 1024
LINK_SHA = re.compile(r'[0-9a-f]{64}')
LARK_MESSAGE_ID = re.compile(r'om_[A-Za-z0-9_-]{8,180}')
JOB = re.compile(r'[0-9a-f]{32}')
ACCOUNT = re.compile(r'[A-Za-z0-9_-]{1,120}')
SOURCE = re.compile(r'agent:chat-[A-Za-z0-9_-]{1,120}')
NATIVE_ID = re.compile(r'[A-Za-z0-9_-]{1,256}')


def _id(value):
    if type(value) is int and value > 0 and value.bit_length() <= 256:
        return str(value)
    if isinstance(value, str) and value != '0' and NATIVE_ID.fullmatch(value):
        return value
    return None


def is_acceptance(channel, account, job, receipt):
    """Check the allowlisted adapter receipt, not the generic worker `ok` flag."""
    if (channel not in CHANNELS or not isinstance(account, str) or not ACCOUNT.fullmatch(account)
            or not isinstance(job, dict) or not isinstance(job.get('id'), str) or not JOB.fullmatch(job['id'])
            or job.get('channel') != channel or job.get('account') != account
            or not isinstance(job.get('source'), str) or not SOURCE.fullmatch(job['source'])
            or not isinstance(job.get('peer'), str) or not job['peer'] or ':' in job['peer']
            or job['peer'].strip() != job['peer']
            or job.get('target') != f'channel:{channel}:{account}:{job["peer"]}'):
        return False
    message = job.get('message')
    keys = {'text', 'scope'} if channel == 'qq' else {'text'}
    if (not isinstance(message, dict) or set(message) - keys
            or not isinstance(message.get('text'), str) or not message['text'].strip()
            or not isinstance(receipt, dict) or receipt.get('sent') is not True
            or receipt.get('account') != account or receipt.get('target') != job['peer']
            or receipt.get('text') != message['text']
            or receipt.get('operation') != 'send'
            or any(receipt.get(key) for key in ('idempotencyKey', 'replayed', 'replayBlocked', 'idempotencyConflict', 'error'))
            or any(key in receipt for key in ('parts', 'messageIds'))):
        return False
    platform = receipt.get('result')
    native = _id(receipt.get('messageId'))
    if native is None or not isinstance(platform, dict):
        return False
    code = platform.get('code')
    if code is not None and (type(code) is not int or code != 0):
        return False
    if channel == 'lark':
        data = platform.get('data')
        rid = data.get('message_id') if isinstance(data, dict) else None
        return native == _id(rid)
    if channel == 'bili':
        return (job['peer'].isascii() and job['peer'].isdigit() and job['peer'].lstrip('0') != ''
                and native == _id(platform.get('msg_key')))
    if channel == 'qq':
        return (message.get('scope') in (None, 'user') and receipt.get('scope') == 'user'
                and native == _id(platform.get('id')))
    return (platform.get('channel') == 'im' and type(platform.get('toUserType')) is int
            and platform['toUserType'] == 0 and platform.get('toUid') == job['peer']
            and native == _id(platform.get('msgId')) == _id(platform.get('messageId')))


def _path(home, channel):
    return home / 'plugins' / 'external' / channel / 'state' / 'worker-acceptance-v1.json'


def _read(path, *, link=False):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            attrs = os.fstat(stream.fileno())
            if not stat.S_ISREG(attrs.st_mode) or attrs.st_mode & 0o077 or attrs.st_size > MAX_BYTES:
                raise ValueError('invalid receipt snapshot file')
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > MAX_BYTES:
        raise ValueError('receipt snapshot too large')

    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError('duplicate receipt snapshot key')
        return data

    snapshot = json.loads(raw, object_pairs_hook=unique)
    def good(value):
        if link:
            return (isinstance(value, list) and len(value) == 2 and type(value[0]) is int
                    and 0 < value[0] < 10**14 and isinstance(value[1], str) and LINK_SHA.fullmatch(value[1]))
        return type(value) is int and 0 < value < 10**14

    if (not isinstance(snapshot, dict) or len(snapshot) > MAX_ENTRIES
            or any(not JOB.fullmatch(k) or not good(value) for k, value in snapshot.items())):
        raise ValueError('invalid receipt snapshot')
    return snapshot


def _put(path, key, now, fingerprint=None):
    link = fingerprint is not None
    if path.parent.resolve() != path.parent:
        raise ValueError('unexpected receipt directory')
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lock a separate file: the atomically replaced data inode is not a lock.
    with os.fdopen(os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), 'rb') as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError('invalid receipt lock')
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = lambda entry: entry[0] if link else entry
        snapshot = {k:v for k,v in _read(path, link=link).items() if now - TTL_MS < stamp(v) <= now}
        if key in snapshot:
            # Preserve age. A conflicting claim about one job invalidates its
            # reference until expiry, without affecting the acceptance shelf.
            if not link or snapshot[key][1] in (fingerprint, '0' * 64):
                return True
            snapshot[key][1] = '0' * 64
        else:
            snapshot[key] = [now, fingerprint] if link else now
        if len(snapshot) > MAX_ENTRIES:
            snapshot = dict(sorted(snapshot.items(), key=lambda pair: (stamp(pair[1]), pair[0]))[-MAX_ENTRIES:])
        fd, tmp = tempfile.mkstemp(prefix='.worker-acceptance-',dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(json.dumps(snapshot, separators=(',', ':')).encode('ascii'))
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp,path)
        finally:
            Path(tmp).unlink(missing_ok=True)
    return key in snapshot


def _lark_fingerprint(key, account, peer, native):
    return hashlib.sha256(json.dumps(['lark-worker-reply-link-v1', key, account, peer, native],
                                    ensure_ascii=True, separators=(',', ':')).encode('ascii')).hexdigest()


def observe(home, channel, account, job, receipt):
    """After the adapter returns and before reporting the result to Router."""
    if not is_acceptance(channel, account, job, receipt):
        return False
    key = job['id']
    now = time.time_ns() // 1_000_000
    path = _path(home, channel)
    accepted = _put(path, key, now)
    if channel == 'lark' and accepted:
        native = receipt['messageId']
        data = receipt['result']['data']
        if (isinstance(native, str) and LARK_MESSAGE_ID.fullmatch(native)
                and data.get('chat_id', job['peer']) == job['peer']):
            try:
                _put(path.with_name('worker-lark-reply-link-v1.json'), key, now,
                     _lark_fingerprint(key, account, job['peer'], native))
            except (OSError, ValueError, RuntimeError):
                pass  # optional evidence; the send and its ordinary observation are already done
    return accepted


def lark_links(home):
    path = _path(home, 'lark').with_name('worker-lark-reply-link-v1.json')
    try:
        return _read(path, link=True) if path.parent.resolve() == path.parent else {}
    except (OSError, ValueError, RuntimeError):
        return {}


def lark_job_for_parent(snapshot, account, peer, parent, now):
    """No raw native ID leaves this comparison; multiple matching jobs fail closed."""
    matches = [(job, at) for job, (at, digest) in snapshot.items() if now - TTL_MS < at <= now
               and digest == _lark_fingerprint(job, account, peer, parent)]
    return matches[0] if len(matches) == 1 else None


def lookup(home, channel, job, earliest):
    """Called only after the caller verified the Router job and exact reply."""
    if (channel not in CHANNELS or not isinstance(job, str) or not JOB.fullmatch(job)
            or type(earliest) not in (int, float) or not math.isfinite(earliest) or earliest <= 0):
        return 'not_verified'
    now = time.time_ns() // 1_000_000
    path = _path(home, channel)
    try:
        if path.parent.resolve() != path.parent:
            return 'not_verified'
        at = _read(path).get(job)
        if at is not None and now - TTL_MS < at <= now and earliest * 1000 - 1 <= at:
            return 'adapter_reported_platform_acceptance'
    except (OSError, ValueError, RuntimeError):
        pass
    return 'not_verified'
