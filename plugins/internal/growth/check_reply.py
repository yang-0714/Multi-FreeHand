#!/usr/bin/env python3
"""Read one explicit local delivery; emit locators and states, never message text."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3

from multi_freehand.runtime.calltrace import Reader

AGENT = 'agent:chat-local-default'
CHANNEL = 'channel:local:default:'
SOURCE = re.compile(r'channel:local:default:[^:\s]{1,120}\Z')
RULE = re.compile(r'memory-[0-9a-f]{32}\Z')
REV = re.compile(r'[0-9a-f]{64}\Z')
KEY = re.compile(r'[A-Za-z0-9_-]{1,96}\Z')
HEADING = '## 跨渠道工作检查（只在匹配场景使用，当前请求优先）'


def lines(path):
    with path.open(encoding='utf-8') as source:
        for line in source:
            if line.endswith('\n'):
                yield json.loads(line)


def match_window(rows, delivery):
    open_turn = None
    found = []
    for row in rows:
        if row.get('agent') != AGENT:
            continue
        if row.get('kind') == 'turn_start':
            open_turn = row
        if row.get('kind') == 'turn_end':
            if open_turn and row.get('turn') == open_turn.get('turn'):
                inputs = open_turn.get('inputs') or []
                if any(i.get('id') == delivery for i in inputs):
                    # Don't guess which reply matched when more than one delivery is in the batch.
                    eligible = len(inputs) == 1 and SOURCE.fullmatch(str(inputs[0].get('source', ''))) is not None
                    found.append((open_turn, row, inputs[0] if eligible else None))
            open_turn = None
    return found[0] if len(found) == 1 else None


def content(item, roles):
    if not isinstance(item, dict) or item.get('role') not in roles:
        return []
    blocks = item.get('content')
    if isinstance(blocks, str):
        return [blocks]
    return [b['text'] for b in blocks or [] if isinstance(b, dict) and isinstance(b.get('text'), str)]


def has_rule(reader, request, mid, revision=None):
    for key in request['list']:
        for text in content(reader.blobs.get(key), {'developer', 'system'}):
            if not text.startswith('[harness] turn prefix (rebuilt at the start of each turn'):
                continue
            for section in text.split('\n\n'):
                if section.startswith(HEADING + '\n') and any(
                        line.startswith(f'经验编号：{mid}。') and (revision is None or line.startswith(
                            f'经验编号：{mid}。版本：{revision}。')) for line in section.splitlines()):
                    return True
    return False


def calls(reader, request):
    for x in reader.output(request['n']) or []:
        if not isinstance(x, dict):
            continue
        if x.get('type') == 'function_call' and x.get('name') == 'message':
            args = json.loads(x.get('arguments', '{}'))
            yield x.get('call_id'), args
        if x.get('role') == 'assistant':
            for b in x.get('content', []):
                if isinstance(b, dict) and b.get('type') == 'tool_use' and b.get('name') == 'message':
                    yield b.get('id'), b.get('input')


def audit(home, delivery, mid, revision=None):
    state = home/'states/chat-local-default'
    out = {'deliveryKey': delivery, 'experienceId': mid, 'input': 'unverified', 'context': 'unverified',
           'reply': 'unverified', 'application': 'unverified', 'feedback': 'unknown'}
    if revision is not None:
        out['revision'] = revision
    window = match_window(lines(state/'events.jsonl'), delivery)
    if window is None:
        return {**out, 'reason':'no_unique_closed_turn'}
    start, end, inbound = window
    out['workerTurn'] = start['turn']
    if inbound is None:
        return {**out, 'reason':'not_a_single_local_user_delivery'}
    body = inbound.get('message') or {}
    cid = body.get('conversation_id')
    source = inbound['source']
    if not isinstance(cid, str) or not cid or not isinstance(body.get('text'), str):
        return {**out, 'reason':'missing_conversation_or_text'}
    # Verify this really reached the user's scoped channel archive, not just an agent queue.
    found = [r for r in lines(state/'local/messages.jsonl') if r.get('scope')=='user'
             and r.get('account')=='default' and r.get('peer')==source[len(CHANNEL):]
             and r.get('raw')==body and type(r.get('at')) is int
             and abs(r['at']/1000 - inbound.get('created_at', start['ts']))<=5]
    if len(found) != 1:
        return {**out, 'reason':'archive_entry_missing_or_ambiguous'}
    out['input'] = 'archived_local_user'
    reader = Reader(state/'trace')
    exact = f'[message] source: {source}\ntarget: {AGENT}\nmessage:\n' + json.dumps(body, ensure_ascii=False, indent=2)
    reqs = [q for q in reader.requests.values() if start['ts']-.001<=q['ts']<=end['ts']+.001]
    reqs.sort(key=lambda q:(q['ts'],q['n']))
    if not reqs or not member(reader, reqs[0], exact, first=True):
        return {**out, 'reason':'first_request_not_bound_to_input'}
    first = reqs[0]
    out['firstRequest'] = first['n']
    out['firstRequestSha256'] = first['sha']
    out['context'] = 'verified_in_first_request' if has_rule(reader, first, mid, revision) else 'absent_in_first_request'
    sent = []
    queued = 0
    dbpath = home/'runtime/local.sqlite3'
    if not dbpath.is_file():
        return {**out, 'reason':'reply_store_unavailable'}
    with sqlite3.connect(dbpath.as_uri()+'?mode=ro', uri=True, timeout=2) as db:
        for q in reqs:
            if not member(reader, q, exact):
                continue
            for call_id, args in calls(reader,q):
                if not call_id or not isinstance(args, dict) or args.get('source')!=AGENT or args.get('target')!=source:
                    continue
                payload = args.get('message')
                if not isinstance(payload, dict) or payload.get('conversation_id', cid)!=cid:
                    continue
                for res in reader.tool_results:
                    if res.get('step')!=q['step'] or res.get('call_id')!=call_id or not (
                            q['ts']-.001<=res.get('ts',0)<=end['ts']+.001):
                        continue
                    try:
                        ret = json.loads(reader.blobs[res['result']])
                    except (KeyError, ValueError, TypeError):
                        continue
                    if (not isinstance(ret,dict) or ret.get('ok') is not True or ret.get('accepted') is not True
                            or ret.get('target')!=source or not KEY.fullmatch(str(ret.get('id','')))):
                        continue
                    queued += 1
                    row = db.execute('SELECT record FROM replies WHERE job=?',(ret['id'],)).fetchone()
                    if row is None:
                        continue
                    rec = json.loads(row[0]); persisted = rec.get('message'); expected = {**payload,'conversation_id':cid}
                    if (rec.get('source')==AGENT and rec.get('target')==source and rec.get('channel')=='local'
                            and persisted==expected and type(rec.get('at')) is int
                            and q['ts']-.001 <= rec['at']/1000 <= end['ts']+.001):
                        sent.append({'request':q['n'], 'requestSha256':q['sha'], 'replyId':ret['id'],
                                     'checkInReplyRequest':has_rule(reader,q,mid,revision)})
    out['reply'] = 'persisted_in_original_conversation' if sent else 'queued_not_verified' if queued else 'not_verified'
    out['outputs'] = sent
    if out['context'] == 'verified_in_first_request' and any(o['checkInReplyRequest'] for o in sent):
        out['application'] = 'needs_review_of_actual_change'
    return out


def member(reader, request, exact, first=False):
    keys = request.get('inputs',[]) if first else request['list']
    return (any(k in request['list'] and exact in content(reader.blobs.get(k), {'user'}) for k in keys)
            and reader.check(request['n']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--delivery', required=True)
    parser.add_argument('--experience', required=True)
    parser.add_argument('--revision', help='Exact shared practice revision when known')
    args = parser.parse_args()
    if (not KEY.fullmatch(args.delivery) or not RULE.fullmatch(args.experience)
            or args.revision is not None and not REV.fullmatch(args.revision)):
        parser.error('invalid delivery, experience identifier or revision')
    try:
        result = audit(args.home.resolve(), args.delivery, args.experience, args.revision)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        result = {'deliveryKey':args.delivery,'reason':'evidence_unavailable_or_incomplete',
                  'application':'unverified','feedback':'unknown'}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
