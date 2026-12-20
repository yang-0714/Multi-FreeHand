"""Find same-channel reviews with a verified Feishu parent, never infer sentiment."""
from __future__ import annotations

from collections import Counter
import json
import time

from _shared import worker_receipts
import channel_reply as reply

MAX_SIGNALS = 16
MAX_SKIPS = 32


def native_reference(row):
    if not isinstance(row, dict):
        return None
    row_sender, row_peer, row_id = (row.get(key) for key in ('sender', 'peer', 'id'))
    if not all(isinstance(value, str) for value in (row_sender, row_peer, row_id)):
        return None
    raw = row.get('raw')
    if not isinstance(raw, dict):
        return None
    header, event = raw.get('header'), raw.get('event')
    if not isinstance(header, dict) or header.get('event_type') != 'im.message.receive_v1' or not isinstance(event, dict):
        return None
    msg, actor = event.get('message'), event.get('sender')
    if not isinstance(msg, dict) or not isinstance(actor, dict):
        return None
    sender = actor.get('sender_id')
    mid, parent = msg.get('message_id'), msg.get('parent_id')
    if (actor.get('sender_type') != 'user' or not isinstance(sender, dict)
            or sender.get('open_id') != row_sender or msg.get('message_type') != 'text'
            or msg.get('chat_type') != 'p2p' or msg.get('chat_id') != row_peer or mid != row_id
            or any(not isinstance(x, str) or not worker_receipts.LARK_MESSAGE_ID.fullmatch(x) for x in (mid,parent))
            or mid == parent or not isinstance(msg.get('content'), str) or len(msg['content']) > 16384):
        return None
    try:
        body = json.loads(msg['content'])
    except (ValueError, RecursionError):
        return None
    text = body.get('text') if isinstance(body, dict) else None
    return parent if isinstance(text, str) and text.strip() else None


def discover(home, base, life, account, history, work_at):
    if not history:
        return None
    archive = reply.archive_snapshot(base, 'lark')
    links = worker_receipts.lark_links(home)
    if not archive or not links:
        return None
    starts = [r for r in life if r.get('kind') == 'turn_start']
    windows = list(reply.windows(life))
    owners = Counter(item.get('id') for start in starts for item in start.get('inputs') or []
                     if isinstance(item, dict) and isinstance(item.get('id'), str))
    native_events = Counter(r['id'] for r in archive if r.get('account') == account and isinstance(r.get('id'), str))
    now = time.time_ns() // 1_000_000
    used = {sig['deliveryKey'] for rec in history.values()
            for sig in rec.get('feedbackSources', [])}
    skipped = {key for rec in history.values() for key in rec.get('feedbackSkipped', [])}
    originals = {}
    for key, rec in history.items():
        if (rec.get('status') != 'reviewed_reply_change' or len(rec.get('feedbackSources', [])) >= MAX_SIGNALS
                or len(rec.get('feedbackSkipped', [])) >= MAX_SKIPS or rec.get('jobId') not in links or owners[key] != 1):
            continue
        if rec['jobId'] in originals:
            originals[rec['jobId']] = None
            continue
        old = next(((start, end, pair) for start, end in windows
                    if (pair := reply.one(start, 'lark', account)) and pair[0]['id'] == key), None)
        if old is None:
            continue
        start, end, (item, peer) = old
        status, source = reply.archive_match(archive, 'lark', account, item, peer, starts)
        if (status == 'archived_direct_channel_input' and end.get('status') == 'replied'
                and isinstance(source.get('sender'), str) and source['sender']
                and work_at - reply.ARCHIVE_TTL < item['created_at'] <= start['ts']
                and source['at'] / 1000 <= end['ts']
                and rec.get('workerTurn') == start['turn']):
            originals[rec['jobId']] = (key, peer, source['sender'], start['ts'], end['ts'])
    if not any(originals.values()):
        return None
    for start, end in reversed(windows):
        pair = reply.one(start, 'lark', account)
        if not pair or end.get('status') != 'replied' or end['ts'] > work_at:
            continue
        item, peer = pair
        key = item['id']
        if not isinstance(item['message'].get('event'), dict):
            continue  # The local lark-cli output schema is flat and has no parent_id.
        if (key in used or key in skipped or owners[key] != 1
                or not work_at - reply.ARCHIVE_TTL < item['created_at'] <= start['ts']):
            continue
        status, event = reply.archive_match(archive, 'lark', account, item, peer, starts)
        if status != 'archived_direct_channel_input' or not isinstance(event.get('sender'), str) or not event['sender']:
            continue
        # A replay with a second retained archive row is ambiguous, even if
        # only one row matched this delivery's exact text and time.
        if native_events[event['id']] != 1:
            continue
        parent = native_reference(event)
        if parent is None:
            continue
        bound = worker_receipts.lark_job_for_parent(links, account, peer, parent, now)
        if not bound or (old := originals.get(bound[0])) is None:
            continue
        original, same_peer, same_sender, began, ended = old
        if (peer == same_peer and event['sender'] == same_sender
                and began * 1000 - 1 <= bound[1] < event['at'] <= item['created_at'] * 1000 + 1
                and ended < start['ts']):
            return {'deliveryKey': original, 'feedbackDeliveryKey': key, 'archiveAt': event['at'],
                    'workerTurn': start['turn'], 'link': 'verified_native_parent'}
    return None
