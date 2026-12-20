"""Report the last completed Worker's end separately from its final model response."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re

LIMIT = 512 * 1024
RECHECK_LIMIT = 2 * 1024 * 1024
TRACE_BLOBS_TAIL = 1024 * 1024
TRACE_BLOBS_LIMIT = 32 * 1024 * 1024
TRACE_BLOB_ROW = 64 * 1024
SHA = re.compile(r'[0-9a-f]{64}\Z')
EMPTY_RETRY_ERROR = ('the model returned no assistant text or tool calls in 3 consecutive responses; '
                     'no final answer was received')
EMPTY_RETRY_OUTPUT = 'model_empty_retries_exhausted'


def tail(path, limit):
    if path.resolve() != path:
        raise ValueError('Redirected runtime log')
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        offset = max(0, size-limit)
        stream.seek(max(0,offset-1))
        partial = bool(offset and stream.read(1) != b'\n')
        data = stream.read(limit)
    if partial:
        data = data.partition(b'\n')[2]
    if not data.endswith(b'\n'):
        raise ValueError('Truncated runtime log')
    for line in data.split(b'\n')[:-1]:
        if line:
            row = json.loads(line)
            if not isinstance(row,dict):
                raise ValueError('Invalid runtime record')
            yield row


def trace_blobs(path, hashes, *, scan_window=None):
    # Native Trace.put deduplicates by digest. The response is recent, but the
    # exact blob it references may be older. Inspect only referenced rows.
    def selected(raw, wanted):
        hits = {}
        for h in wanted:
            prefix = b'\n{"h":"'+h.encode('ascii')+b'","v":'
            at = raw.find(prefix)
            if at < 0:
                continue
            end = raw.find(b'\n',at+1,min(len(raw),at+1+TRACE_BLOB_ROW))
            if end < 0 or raw.find(prefix,end) >= 0:
                raise ValueError('Oversized or duplicate response blob')
            row = json.loads(raw[at+1:end])
            value = row['v']
            encoded = json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')
            if row.get('h')!=h or hashlib.sha256(encoded).hexdigest()!=h or not isinstance(value,dict):
                raise ValueError('Response blob does not match digest')
            hits[h] = value
        return hits

    def signature(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    if path.resolve() != path:
        raise ValueError('Redirected runtime log')
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        size = before.st_size
        def read(limit):
            offset = max(0,size-limit)
            stream.seek(max(0,offset-1))
            data = stream.read(size-max(0,offset-1))
            if len(data)!=size-max(0,offset-1) or not data.endswith(b'\n'):
                raise ValueError('Truncated runtime log')
            return data if offset else b'\n'+data

        if scan_window is not None:
            # An explicit wider diagnostic checks uniqueness across its selected
            # window, including when a matching row already exists in the tail.
            values = selected(read(scan_window),hashes)
        else:
            values = selected(read(TRACE_BLOBS_TAIL),hashes)
            if len(values)!=len(hashes) and size>TRACE_BLOBS_TAIL:
                values = selected(read(TRACE_BLOBS_LIMIT),hashes)
        if signature(before)!=signature(os.fstat(stream.fileno())) or signature(before)!=signature(path.stat()):
            raise ValueError('Runtime log changed during inspection')
    return values


def verified_empty(trace, model, start, end, limit):
    """Return a narrow empty-output classification, or None if unverified."""
    n = model['request']
    journal_at = model['ts']
    hits = {'request':[], 'response':[]}
    for row in tail(trace/'requests.jsonl', limit):
        kind = row.get('kind')
        if kind in hits and type(row.get('n')) is int and row['n'] == n:
            hits[kind].append(row)
    if not all(len(group)==1 for group in hits.values()):
        return None
    req, ret = hits['request'][0], hits['response'][0]
    sent, recv = req.get('ts'), ret.get('ts')
    if (req.get('step')!=model['turn'] or type(req.get('step')) is not int
            or type(sent) not in (int,float) or type(recv) not in (int,float)
            or not (round(start['ts'],3) <= sent <= recv <= round(end['ts'],3))
            or abs(journal_at-recv)>.01 or ret.get('ok') is not True or ret.get('status')!='completed'):
        return None
    return empty_output(trace, ret.get('output'))


def empty_output(trace, hashes):
    if (not isinstance(hashes,list) or len(hashes)>8
            or not all(isinstance(h,str) and SHA.fullmatch(h) for h in hashes)):
        return None
    if not hashes:
        return 'empty_output_after_tools'
    values = trace_blobs(trace/'blobs.jsonl',set(hashes))
    if not all(h in values for h in hashes):
        return None
    if all(empty_item(values[h]) for h in hashes):
        return 'empty_output_after_tools'
    if (any(empty_item(values[h]) for h in hashes)
            and all(empty_item(values[h]) or opaque_reasoning(values[h]) for h in hashes)):
        return 'empty_visible_output_with_reasoning'
    return None


def empty_item(item):
    if item.get('type')!='message' or item.get('role')!='assistant' or item.get('status')!='completed':
        return False
    content = item.get('content')
    return (isinstance(content,list) and all(isinstance(b,dict) and b.get('type')=='output_text'
            and isinstance(b.get('text'),str) and b['text']=='' for b in content))


def opaque_reasoning(item):
    # This exact Responses shape carries opaque continuation data only. Do not
    # classify other shapes by type alone or project the encrypted value.
    return (set(item)=={'type','id','content','summary','encrypted_content'}
            and item['type']=='reasoning' and isinstance(item['id'],str) and bool(item['id'])
            and item['content']==[] and item['summary']==[]
            and isinstance(item['encrypted_content'],str) and bool(item['encrypted_content']))


def prior_window(rows, eligible=None):
    active = previous = None
    ends = gates = 0
    for row in rows:
        kind = row.get('kind')
        if kind == 'turn_start':
            active, ends, gates = row, 0, 0
        elif active is not None:
            if kind == 'tool_end':
                ends += 1
            elif kind == 'expect_gate':
                gates += 1
            elif kind == 'turn_end' and row.get('turn') == active.get('turn'):
                if eligible is None or eligible(active):
                    previous = active, row, ends, gates
                active = None
    return previous


def end_step(path, start, end, tool_results, gates, trace, limit):
    try:
        model = None
        count = 0
        text = False
        assistant_seen = False
        for row in tail(path,limit):
            at = row.get('ts')
            if type(at) not in (float,int) or not start['ts']-.001 < at < end['ts']+.001:
                continue
            kind = row.get('kind')
            if kind == 'model_call':
                model = row
                count = 0
                text = False
                assistant_seen = False
            elif model is not None and row.get('turn') == model.get('turn'):
                if kind == 'assistant':
                    assistant_seen = True
                    reply = row.get('text')
                    text |= (isinstance(reply,str) and bool(reply.strip())
                             and reply[:2000] == end.get('summary'))
                elif kind == 'tool_call':
                    count += 1
        if (not model or type(model.get('turn')) is not int or type(model.get('request')) is not int
                or model['ts'] < round(start['ts'],3) or model['ts'] > round(end['ts'],3)
                or model.get('status') != 'completed'
                or model.get('incomplete') not in (False,None)):
            return None
        if count:
            result = 'tool_calls_recorded'
        elif text and end.get('status') in ('replied','done'):
            result = 'text_no_tool_calls'
        elif (trace is not None and tool_results>0 and gates==0 and not assistant_seen
              and end.get('status') in ('replied','done') and end.get('summary')==''):
            result = verified_empty(trace,model,start,end,limit)
            if result is None:
                return None
        else:
            return None
        return {'modelRequest':model['request'],'modelStep':model['turn'],'finalOutput':result}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, RuntimeError):
        return None


def terminal_empty_retries(journal, trace, start, end, tools, gates, limit):
    """Three successful native calls with no visible output, not an HTTP failure."""
    if (trace is None or tools or gates or end.get('status')!='error'
            or end.get('summary')!=EMPTY_RETRY_ERROR):
        return None
    try:
        beginning, finished = round(start['ts'],3), round(end['ts'],3)

        def in_window(row):
            stamp = row.get('ts')
            return type(stamp) in (int,float) and beginning<=stamp<=finished

        records = [r for r in tail(journal,limit) if in_window(r)]
        prefixes = [r for r in records if r.get('kind')=='turn_prefix']
        models = [r for r in records if r.get('kind')=='model_call']
        if (len(prefixes)!=1 or len(models)!=3
                or any(r.get('kind') in ('assistant','tool_call','tool_result','tool_error') for r in records)
                or any(type(m.get(k)) is not int or m[k]<1 for m in models for k in ('turn','request'))
                or any(m.get('status')!='completed' or m.get('incomplete') not in (None,False) for m in models)
                or any(b['turn']!=a['turn']+1 or b['request']<=a['request'] or b['ts']<=a['ts']
                       for a,b in zip(models,models[1:]))):
            return None

        refs = {m['request']:[] for m in models}
        for row in tail(trace/'requests.jsonl',limit):
            kind,n = row.get('kind'),row.get('n')
            if kind in ('request','response') and type(n) is int and n in refs:
                refs[n].append(row)
            elif kind in ('request','response','tool_result') and in_window(row):
                return None

        previous = prefixes[0]['ts']
        proven = []
        for model in models:
            pair = refs[model['request']]
            if len(pair)!=2:
                return None
            req,ret = pair
            sent,recv = req.get('ts'),ret.get('ts')
            if (req['kind']!='request' or ret['kind']!='response'
                    or type(req.get('step')) is not int or req['step']!=model['turn']
                    or not (in_window(req) and in_window(ret) and previous<=sent<=recv
                            and abs(model['ts']-recv)<=.01)
                    or ret.get('ok') is not True or ret.get('status')!='completed'
                    or not isinstance(ret.get('output'),list)):
                return None
            previous = recv
            proven.append(ret['output'])
        if finished-previous>2 or not all(empty_output(trace, output) for output in proven):
            return None
        return {'modelRequest':models[-1]['request'],'modelStep':models[-1]['turn'],
                'finalOutput':EMPTY_RETRY_OUTPUT}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,RecursionError,RuntimeError):
        return None


def terminal_rate_limit(trace, start, end, limit):
    """Only classify a provider model failure with matching terminal runtime evidence."""
    if trace is None or end.get('status')!='error':
        return None
    try:
        text = end.get('summary')
        if not isinstance(text,str) or len(text)>2000:
            return None
        summary = re.fullmatch(r'[^\s:]{1,255} (?:answered HTTP (400)|is limiting requests from this account \(HTTP (429)\)(?:, still after retrying for [0-9]+s)?): (.+)',text)
        if not summary:
            return None
        status = int(summary[1] or summary[2])
        beginning, finished = round(start['ts'],3), round(end['ts'],3)
        requests, responses = {}, {}
        for row in tail(trace/'requests.jsonl',limit):
            kind, ref, stamp = row.get('kind'),row.get('n'),row.get('ts')
            if (kind not in ('request','response') or type(ref) is not int or ref<1
                    or type(stamp) not in (int,float) or not math.isfinite(stamp)):
                continue
            group = requests if kind=='request' else responses
            group.setdefault(ref,[]).append(row)
        fresh = [row for group in requests.values() for row in group if beginning<=row['ts']<=finished]
        if not fresh:
            return None
        last = max(fresh,key=lambda row:row['ts'])
        n, step, sent = last['n'],last.get('step'),last['ts']
        if (type(step) is not int or step<1 or len(requests[n])!=1 or len(responses.get(n,[]))!=1
                or sum(row['ts']==sent for row in fresh)!=1):
            return None
        ret = responses[n][0]
        error = ret.get('error')
        # The Worker end follows the rejecting HTTP response, not merely a failed
        # attempt from earlier in a successful turn. No response output is inferred.
        if (ret.get('ok') is not False or ret.get('error_type')!='HTTPStatusError'
                or type(ret.get('status')) is not int or ret['status']!=status or 'output' in ret
                or not sent<=ret['ts']<=finished or finished-ret['ts']>.25
                or not isinstance(error,str) or not 0<len(error)<=8192):
            return None
        doc = json.loads(error)
        inner = doc.get('error') if isinstance(doc,dict) else None
        if not isinstance(inner,dict) or not isinstance(inner.get('message'),str):
            return None
        detail = inner['message']
        if summary[3] not in detail:
            return None
        if status==400:
            if (inner.get('code')!='-4309' or not re.search(r'\brate_limit_exceeded\b',detail)
                    or not summary[3].endswith('exceeded token rate limit.')):
                return None
        elif inner.get('code') not in ('rate_limit_exceeded','rate_limit_error'):
            return None
        return {'modelRequest':n,'modelStep':step,'finalOutput':'provider_rate_limit_no_output'}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,RecursionError,RuntimeError):
        return None


def observation(path, rows, trace=None, *, eligible=None, limit=LIMIT):
    previous = prior_window(rows, eligible)
    if not previous:
        return None
    start, end, count, gates = previous
    if (type(start.get('turn')) is not int or end.get('status') not in ('replied','done','error','cancelled')
            or type(start.get('ts')) not in (float,int) or type(end.get('ts')) not in (float,int)
            or not start['ts'] < end['ts']):
        return None
    if end['status']=='error' and end.get('summary')==EMPTY_RETRY_ERROR:
        # Conflicting evidence must not turn a fixed no-output error into a
        # claimed terminal tool call. The independent whole-turn count remains.
        output = terminal_empty_retries(path,trace,start,end,count,gates,limit)
    else:
        output = (terminal_rate_limit(trace,start,end,limit)
                  or end_step(path,start,end,count,gates,trace,limit))
    return {'workerTurn':start['turn'], 'workerEnd':end['status'], 'wholeTurnToolResults':count,
            'expectGateEvents':gates, **(output or {'finalOutput':'unverified'})}
