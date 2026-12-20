"""One evidence-backed continuation: compare two actual channel ending scans."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time

import ending
import shared_read
import work_item

DESCRIPTION = '完成已登记的渠道收尾对照'
HEADING = '## 成长链路：可立即执行的工作'
BASELINE = 'growth-channel-endings-20261220.json'
TTL_MS = 30 * 60 * 1000
BINDINGS = ('local', 'lark', 'bili', 'tieba', 'qq', 'github')
CHOICES = ('latestCompleted', 'latestRouterCompleted')
KEY = re.compile(r'[A-Za-z0-9_-]{1,96}\Z')
WORK_ID = re.compile(r'work-[0-9a-f]{32}\Z')
OUTPUTS = {'unverified','text_no_tool_calls','empty_output_after_tools',
           'empty_visible_output_with_reasoning','tool_calls_recorded','provider_rate_limit_no_output',
           ending.EMPTY_RETRY_OUTPUT}


def cutoff(snapshot):
    stamp = snapshot.get('cutoffAt') if isinstance(snapshot,dict) else None
    return stamp if type(stamp) in (int,float) and math.isfinite(stamp) and stamp>0 else None


def summary(snapshot, channel, choice):
    channels = snapshot.get('channels')
    row = channels.get(channel) if isinstance(channels,dict) else None
    row = row.get(choice) if isinstance(row,dict) else None
    if not isinstance(row,dict):
        return None
    at, n, out = row.get('endedAt'), row.get('wholeTurnToolResults'), row.get('finalOutput')
    if (type(at) not in (int,float) or not 0<at<cutoff(snapshot) or type(n) is not int or n<0
            or type(row.get('workerTurn')) is not int or not isinstance(out,str) or out not in OUTPUTS):
        return None
    return {k:row[k] for k in ('workerTurn','endedAt','wholeTurnToolResults','finalOutput')}


def signature(blob):
    return hashlib.sha256(blob).hexdigest()


def baseline(blob):
    try:
        source = json.loads(blob)
        if cutoff(source) is not None and isinstance(source.get('channels'),dict):
            return source
    except (TypeError,ValueError,RecursionError):
        pass
    return None


def compare(before, after):
    if cutoff(before) is None or cutoff(after) is None or cutoff(before)>=cutoff(after):
        raise ValueError('Comparison requires two ordered observed cutoffs')
    changes = []
    for channel in BINDINGS:
        for choice in CHOICES:
            old,new = summary(before,channel,choice),summary(after,channel,choice)
            if old==new:
                continue
            # Even a new completed turn is runtime evidence, not proof of its purpose or completion.
            state = ('comparison_unverified' if (not old or not new or new['endedAt']<=old['endedAt']
                      or new['finalOutput']=='unverified') else
                     'model_rate_limit' if new['finalOutput']=='provider_rate_limit_no_output' else
                     'model_empty_retries' if new['finalOutput']==ending.EMPTY_RETRY_OUTPUT else
                     'zero_tool_text' if new['wholeTurnToolResults']==0 and new['finalOutput']=='text_no_tool_calls' else
                     'work_recorded' if new['wholeTurnToolResults'] else 'ending_only')
            changes.append({'channel':channel,'scope':choice,'classification':state,'before':old,'after':new})
    return changes


def trigger_key(item, start, deliveries, pilot, is_router):
    if not isinstance(item,dict) or item.get('status')!='ready' or not start or not deliveries:
        return None
    if (not isinstance(item.get('workId'),str) or not WORK_ID.fullmatch(item['workId'])
            or type(item.get('expiresMs')) is not int or time.time()*1000>=item['expiresMs']
            or type(start.get('ts')) not in (int,float) or not item['sourceAt']<start['ts']):
        return None
    if not KEY.fullmatch(str(deliveries[0].get('id',''))) or any(r.get('id')==item['sourceKey'] for r in deliveries):
        return None
    if is_router:
        return deliveries[0]['id']
    matches = []
    for r in deliveries:
        if (r.get('source')==pilot and r.get('description')==DESCRIPTION
                and isinstance(r.get('message'),dict) and r['message'].get('workId')==item['workId']):
            matches.append(r.get('id'))
        elif not re.fullmatch(r'agent:task-[0-9]+',str(r.get('source',''))):
            return None
    return (matches[0] if len(matches)==1 and isinstance(matches[0],str)
            and KEY.fullmatch(matches[0]) and sum(r.get('id')==matches[0] for r in deliveries)==1 else None)


def cue(item):
    return (HEADING+'\n'+f'待办 {item["workId"]}：对照两份已取得的六渠道收尾证据。'
            f'基线 {item["baselineSha256"]}；新截面 Worker {item["sourceTurn"]} / {item["sourceAt"]}。\n'
            f'现在运行 `growth finish_endings_comparison {{"workId":"{item["workId"]}"}}`，'
            '先看哪些是新零工具轮、哪些仍是旧轮，再按原工作目标判是否还欠行动。只衡量工具数不能判完成。')


def prefix_proof(base, start, deliveries, item):
    # Bind completion to the exact structured work-item section in the first
    # request, rather than accepting an old cue or a tool echo.
    projected = work_item.from_endings(item)
    section = work_item.render(projected) if projected is not None else cue(item)
    return section_proof(base, start, deliveries, section)


def section_proof(base, start, deliveries, section, *, selected=None):
    try:
        journal = base/'session/log/journal.jsonl'
        trace = base/'trace'
        cap = 64 * 1024 * 1024
        if any(p.resolve()!=p for p in (journal,trace)) or any(
                p.resolve()!=p or not p.is_file() or p.stat().st_size>cap
                for p in (trace/'requests.jsonl',trace/'blobs.jsonl')):
            return None
        proof = shared_read.first_prefix(list(ending.tail(journal,ending.LIMIT)),trace,start,deliveries)
        if not proof or proof[1].rstrip('\n').split('\n\n').count(section)!=1:
            return None
        if selected is not None and not shared_read.practice_marker(proof[1],selected):
            return None
        return proof[0]
    except (OSError,ValueError,TypeError,RuntimeError,RecursionError):
        return None
    return None
