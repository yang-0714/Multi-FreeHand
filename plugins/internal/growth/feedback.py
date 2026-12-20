"""Attribute reviewed, explicit local feedback only to its demonstrated reply."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing

import adoption
from application import WATCH
from check_reply import AGENT, SOURCE, match_window

LIMIT = 16
CANDIDATE_LIMIT = 12
# Viewer currently transmits only text and conversation_id. Discovery requires
# an explicitly delimited quote rather than guessing where a quote starts.
QUOTED = re.compile(r'「([^「」\r\n]{12,160})」|“([^“”\r\n]{12,160})”|"([^"\r\n]{12,160})"')


def parse(args):
    fields = {'watchId', 'feedbackDeliveryKey', 'outcome'}
    if set(args) not in (fields, fields|{'quote'}):
        raise ValueError('Provide watchId, feedbackDeliveryKey, outcome and, for a quoted reply, quote')
    wid, loc, outcome = args['watchId'], args['feedbackDeliveryKey'], args['outcome']
    quote = args.get('quote')
    if (not isinstance(wid,str) or not WATCH.fullmatch(wid) or not isinstance(loc,str)
            or not adoption.KEY.fullmatch(loc) or outcome not in ('positive','negative')):
        raise ValueError('Require a reviewed positive or negative outcome and valid local identifiers')
    if 'quote' in args and (not isinstance(quote,str) or len(quote.strip())<12 or len(quote)>160):
        raise ValueError('Use a distinctive exact quote of 12–160 characters')
    return wid,loc,outcome,quote


def proof(home, rows, record, loc, quote, *, archive=None, _discovery=False):
    old = match_window(rows,record['deliveryKey'])
    new = match_window(rows,loc)
    if not old or not new:
        raise ValueError('The original or feedback turn cannot be uniquely verified in retained events')
    old_start, old_end, original = old
    start, end, inbound = new
    if (not all(type(item.get('ts')) in (float,int) for item in (old_start,old_end,start,end))
            or not original or not inbound or end.get('status') not in ('replied','done')
            or end['ts'] < start['ts'] or start['ts'] <= old_end['ts']
            or inbound.get('source') != original.get('source')
            or not SOURCE.fullmatch(inbound.get('source',''))):
        raise ValueError('Feedback must be a later, single user delivery from the original local peer')
    body = inbound.get('message')
    started = inbound.get('created_at')
    if (not isinstance(body,dict) or not isinstance(original.get('message'),dict)
            or not isinstance(body.get('conversation_id'),str) or not body['conversation_id']
            or body['conversation_id'] != original['message'].get('conversation_id')
            or not isinstance(body.get('text'),str) or not body['text'].strip()
            or type(started) not in (int,float) or not old_end['ts'] < started <= start['ts']):
        raise ValueError('Feedback must be archived in the original conversation after the original turn')
    if archive is None:
        archive = adoption.archive_tail(home)
    index = adoption.archive_match(start, archive)
    if index is None:
        raise ValueError('The feedback archive entry is missing or ambiguous')
    # An archive row may correspond to at most one closed delivery. The Local
    # archive does not carry the generated delivery ID.
    same = [row for row in rows if row.get('kind')=='turn_start' and adoption.key(row)
            and type(row['inputs'][0].get('created_at')) in (int,float)
            and adoption.archive_match(row,archive)==index]
    if len(same)!=1:
        raise ValueError('The feedback archive entry is missing or ambiguous')
    path = home/'runtime/local.sqlite3'
    peer = inbound['source'].split(':',3)[3]
    cid = body['conversation_id']
    try:
        if not path.is_file() or path.resolve() != path:
            raise ValueError('Local reply store is unavailable')
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.04 if _discovery else 2)) as db:
            row = db.execute('SELECT record FROM replies WHERE job=?',(record['replyId'],)).fetchone()
            sent = json.loads(row[0]) if row else {}
            payload = sent.get('message') or {}
            if (sent.get('source')!=AGENT or sent.get('target')!=inbound['source'] or sent.get('channel')!='local'
                    or sent.get('account')!='default' or sent.get('peer')!=peer or payload.get('conversation_id')!=cid
                    or type(sent.get('at')) is not int or not old_start['ts']-.001<=sent['at']/1000<=old_end['ts']+.001):
                raise ValueError('The reviewed reply cannot be verified in the original conversation')
            if 'reply_to' in body:
                if body['reply_to'] != record['replyId'] or quote is not None:
                    raise ValueError('The feedback explicitly identifies another reply or has conflicting selectors')
                basis = 'explicit_reply_reference'
            else:
                if quote is None or quote not in body['text'] or quote not in str(payload.get('text','')):
                    raise ValueError('Same conversation is not enough; require a unique exact quote or explicit reply reference')
                matches = db.execute('''SELECT job FROM replies WHERE
                  json_extract(record,'$.source')=? AND json_extract(record,'$.target')=?
                  AND json_extract(record,'$.channel')='local' AND json_extract(record,'$.message.conversation_id')=?
                  AND json_extract(record,'$.at') < ? AND instr(json_extract(record,'$.message.text'),?) > 0
                  LIMIT 2''',(AGENT,inbound['source'],cid,started*1000,quote)).fetchall()
                if matches!=[(record['replyId'],)]:
                    raise ValueError('The quote does not uniquely identify this reply')
                basis = 'unique_exact_reply_quote'
    except (sqlite3.Error, OSError, AttributeError, TypeError) as exc:
        raise ValueError('Local reply evidence is unavailable') from exc
    return {'deliveryKey':loc,'workerTurn':start['turn'],'at':archive[index]['at'],'link':basis}


def discover(home, rows, record, excluded):
    """Find one unresolved reference for a human review, never a sentiment."""
    old = match_window(rows, record['deliveryKey'])
    if old is None or not old[2] or type(old[1].get('ts')) not in (int,float):
        return None
    original = old[2]
    original_cid = (original.get('message') or {}).get('conversation_id')
    if not original_cid:
        return None
    ranked = []
    for row in reversed(rows):
        if row.get('kind') != 'turn_start' or type(row.get('ts')) not in (int,float) or row['ts'] <= old[1]['ts']:
            continue
        loc = adoption.key(row)
        if not loc or loc in excluded:
            continue
        inbound = row['inputs'][0]
        body = inbound['message']
        if inbound['source'] != original['source'] or body['conversation_id'] != original_cid:
            continue
        if 'reply_to' in body:
            selectors = [None] if body['reply_to'] == record['replyId'] else []
        else:
            selectors = [a or b or c for a,b,c in QUOTED.findall(body['text'][:4096])][:2]
            selectors = [q for q in selectors if len(q.strip())>=12]
        if selectors:
            ranked.append((loc,selectors))
        if len(ranked)>=CANDIDATE_LIMIT:
            break
    if not ranked:
        return None
    archive = adoption.archive_tail(home)
    if not archive:
        return None
    for loc,selectors in reversed(ranked):
        for quote in selectors:
            try:
                return proof(home,rows,record,loc,quote,archive=archive,_discovery=True)
            except ValueError:
                continue
    return None


def classification(entries):
    values = {item['outcome'] for item in entries}
    return 'mixed' if len(values)>1 else next(iter(values),'unknown')
