"""Small event gate for the first real local conversation, not an application classifier."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from typing import Any

LOCAL_SOURCE = re.compile(r'channel:local:default:[^:\s]{1,120}\Z')
KEY = re.compile(r'[A-Za-z0-9_-]{1,96}\Z')
MID = re.compile(r'memory-[0-9a-f]{32}\Z')
SHA = re.compile(r'[0-9a-f]{64}\Z')
ARCHIVE_LIMIT = 256 * 1024
ARCHIVE_RETENTION_MS = 24 * 60 * 60 * 1000


def configured_practice(config) -> dict | None:
    """Opt in to a known practice taxonomy only for one exact reviewed revision."""
    practice = config.get('resultEvidencePractice')
    if (isinstance(practice, dict) and set(practice) == {'memoryId', 'revision'}
            and isinstance(practice['memoryId'], str) and MID.fullmatch(practice['memoryId'])
            and isinstance(practice['revision'], str) and SHA.fullmatch(practice['revision'])):
        return practice
    return None


def shared_revision(ctx, *, complete_section=False) -> dict | None:
    path = ctx.home/'plugins/internal/memory/cli.py'
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            return None
        op = 'shared_current_proof' if complete_section else 'shared_current'
        proc = subprocess.run([sys.executable, str(path), op], input=json.dumps({'agent':ctx.agent}),
                              text=True, capture_output=True, timeout=2, check=True)
        result = json.loads(proc.stdout)
        if (isinstance(result,dict) and MID.fullmatch(str(result.get('memoryId', '')))
                and SHA.fullmatch(str(result.get('revision', '')))
                and (not complete_section or SHA.fullmatch(str(result.get('sectionSha256', ''))))):
            return result
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def key(start: dict) -> str | None:
    items = start.get('inputs')
    if not isinstance(items,list) or len(items)!=1 or not isinstance(items[0],dict):
        return None
    row = items[0]
    body = row.get('message')
    # Source belongs to the envelope, not strings inside the body.
    if (not LOCAL_SOURCE.fullmatch(str(row.get('source',''))) or not isinstance(body,dict)
            or not isinstance(body.get('text'),str) or not body['text'].strip()
            or not isinstance(body.get('conversation_id'),str) or not body['conversation_id']):
        return None
    ref = row.get('id')
    return ref if isinstance(ref,str) and KEY.fullmatch(ref) else None


def arrival_ref(start, watch, *, include_skipped=False):
    if not start or not isinstance(watch,dict) or watch.get('closed') or len(watch.get('skipped',[]))>=32:
        return None
    ref = key(start)
    if not ref or (not include_skipped and ref in watch.get('skipped',[])):
        return None
    born, began = start['inputs'][0].get('created_at'), start.get('ts')
    if (type(born) not in (float,int) or type(began) not in (float,int)
            or not (born*1000 > watch['sinceMs'] and began>=born)):
        return None
    return ref


def candidate(rows: list[dict], watch: dict, home, wanted: str | None = None) -> tuple[dict | None, bool, bool]:
    """First archived closed local delivery. A lookalike envelope is not enough."""
    began = None
    closed = []
    covered = False
    for row in rows:
        ts = row.get('ts')
        if type(ts) in (int,float) and ts*1000 <= watch['sinceMs']:
            covered = True
        if row.get('kind')=='turn_start':
            ref = arrival_ref(row, watch, include_skipped=True)
            began = ((ref,row) if ref and type(row.get('turn')) is int else None)
        elif row.get('kind')=='turn_end':
            if began and row.get('turn')==began[1]['turn'] and row.get('status') in ('replied','done'):
                closed.append(began)
            began = None
    skipped = set(watch.get('skipped',[]))
    if not any(ref not in skipped and (wanted is None or ref==wanted) for ref,_ in closed):
        return None, covered, False
    archive = archive_tail(home)
    # The archive has no delivery ID. Require a one-to-one match in both
    # directions within the retained, eligible turns, or leave it unknown.
    matches = [(ref,row,archive_match(row,archive)) for ref,row in closed]
    for ref,row,index in matches:
        if ref not in skipped and (wanted is None or ref==wanted) and index is not None and sum(
                a==ref or i==index for a,_,i in matches)==1:
            return {'workerTurn':row['turn'],'deliveryKey':ref}, covered, False
    return None, covered, True


def read_status(ctx, watch: Any, rows: list[dict], wanted: str | None = None) -> dict:
    if not isinstance(watch,dict):
        return {'status':'not_armed'}
    view = {'watchId':watch['watchId'], 'memoryId':watch['memoryId'], 'revision':watch['revision']}
    if watch.get('closed'):
        return {**view,'status':'closed','deliveryKey':watch['closed']}
    now = shared_revision(ctx)
    if now is None:
        return {**view,'status':'practice_unavailable'}
    if now!={'memoryId':watch['memoryId'],'revision':watch['revision']}:
        return {**view,'status':'practice_changed'}
    if len(watch.get('skipped',[]))>=32:
        return {**view,'status':'review_limit_reached'}
    later, covered, pending_archive = candidate(rows, watch, ctx.home, wanted)
    if later is not None:
        return {**view,'status':'review_ready',**later,'coverage':'baseline_in_tail' if covered else 'partial_tail'}
    if pending_archive:
        return {**view,'status':'candidate_archive_unverified'}
    if not covered and wanted is None:
        archive_coverage = archive_since(ctx.home, watch['sinceMs'])
        if archive_coverage == 'later_entry':
            return {**view,'status':'archived_arrival_without_candidate','coverage':'local_archive_only'}
        if archive_coverage == 'no_later_entry':
            return {**view,'status':'waiting_for_local_user','coverage':'local_archive_only'}
    return {**view,'status':'waiting_for_local_user' if covered else 'history_not_covered'}


def _archive_snapshot(home):
    path = home/'states/chat-local-default/local/messages.jsonl'
    try:
        if path.resolve() != path:
            return [], False
        with path.open('rb') as stream:
            before = os.fstat(stream.fileno())
            size = stream.seek(0, 2)
            offset = max(0, size-ARCHIVE_LIMIT)
            stream.seek(max(0, offset-1))
            partial = bool(offset and stream.read(1) != b'\n')
            raw = stream.read(size-offset)
            opened, stat = os.fstat(stream.fileno()), path.stat()
        def identity(info):
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

        if not (identity(before)==identity(opened)==identity(stat) and size==before.st_size
                and len(raw)==size-offset and raw.endswith(b'\n')):
            return [], False
        if partial:
            raw = raw.partition(b'\n')[2]
        rows = [json.loads(line) for line in raw.split(b'\n')[:-1]]
        if not all(isinstance(row,dict) for row in rows):
            return [], False
        return rows, True
    except (ValueError, OSError, RuntimeError):
        return [], False


def archive_tail(home):
    return _archive_snapshot(home)[0]


def archive_since(home, since_ms, *, now_ms=None):
    """Use only a complete retained local archive interval, never a turn claim."""
    now_ms = int(time.time()*1000) if now_ms is None else now_ms
    if type(since_ms) is not int or not (now_ms-ARCHIVE_RETENTION_MS < since_ms <= now_ms):
        return None
    rows, complete = _archive_snapshot(home)
    if not complete or not rows:
        return None
    previous = None
    for row in rows:
        at = row.get('at')
        if (type(at) is not int or at<0 or at>now_ms or (previous is not None and at<previous)
                or row.get('scope')!='user' or row.get('account')!='default'):
            return None
        previous = at
    # Require a strictly older record: a boundary timestamp is only precise
    # to milliseconds and could itself be the first arrival after arming.
    if rows[0]['at'] >= since_ms:
        return None
    if rows[-1]['at'] >= since_ms:
        return 'later_entry'
    return 'no_later_entry'


def archive_match(start, rows):
    inbound = start['inputs'][0]
    peer = inbound['source'].split(':', 3)[3]
    found = [i for i,row in enumerate(rows) if row.get('scope')=='user' and row.get('account')=='default'
             and row.get('peer')==peer and type(row.get('at')) is int
             and abs(row['at']/1000-inbound['created_at'])<=5 and row.get('raw')==inbound['message']]
    return found[0] if len(found)==1 else None


def active_arrival(start, watch, home):
    """Check a bounded, genuine arrival. No user material leaves the helper."""
    ref = arrival_ref(start, watch)
    return ref if ref and archive_match(start, archive_tail(home)) is not None else None
