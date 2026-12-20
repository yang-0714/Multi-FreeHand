"""Verify the current Chat's formal shared practice in an actual first request."""
from __future__ import annotations

import hashlib

from multi_freehand.runtime import messages
from multi_freehand.runtime.calltrace import Reader

from check_reply import HEADING, REV, RULE, content

HARNESS = '[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)'


def first_prefix(journal_rows, trace, start, deliveries, *, reader=None):
    """Locate the verified formal prefix immediately before this turn's inputs."""
    if type(start.get('ts')) not in (float,int) or not deliveries:
        return None
    # The first completed logical step establishes the actual successful API
    # request, rather than a failed earlier network attempt of that same step.
    initial = round(start['ts'],3)
    call = next((r for r in journal_rows if r.get('kind')=='model_call'
                 and type(r.get('ts')) in (float,int) and r['ts']>=initial),None)
    if not call or call.get('status')!='completed' or type(call.get('request')) is not int:
        return None
    n = call['request']
    try:
        if any(p.resolve()!=p or not p.is_file() for p in (trace/'requests.jsonl', trace/'blobs.jsonl')):
            return None
        if reader is None:
            reader = Reader(trace)
        q = reader.requests.get(n)
        ret = reader.responses.get(n,[])
        if (not q or len(ret)!=1 or ret[0].get('ok') is not True or ret[0].get('status')!='completed'
                or q.get('step') != call.get('turn') or not initial<=q['ts']<=ret[0]['ts']
                or abs(ret[0]['ts']-call['ts'])>.01 or not reader.check(n)):
            return None
        # Complete inbound envelopes must actually be current-step input items.
        # Chat/Claude notes use user role, so don't trust role alone to identify a prefix.
        qkeys = q['list']
        positions = []
        for item in deliveries:
            exact = messages.render_delivery_text({**item,'target':start['agent']})
            current = [i for i,k in enumerate(qkeys) if k in q.get('inputs',[]) and any(
                s==exact
                for s in content(reader.blobs.get(k),{'user'}))]
            if len(current)!=1:
                return None
            positions.extend(current)
        if len(set(positions))!=len(deliveries) or min(positions)==0:
            return None
        pos = min(positions)-1
        h = qkeys[pos]
        agent_head = f'You are Chat `{start["agent"].split(":",1)[1]}`.'
        hints = [s for s in content(reader.blobs.get(h),{'developer','system','user'})
                 if s.startswith(HARNESS+'\n\n'+agent_head)]
        if h in q.get('inputs',[]) or len(hints)!=1:
            return None
        return {'request':n,'modelStep':q['step'],'requestSha256':q['sha'],'prefixSha256':h}, hints[0]
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,RecursionError):
        return None


def proof(journal_rows, trace, start, deliveries, selected, *, reader=None, complete_section=False):
    """Return locations only; no prefix contents, user text or behavior claims."""
    if (not isinstance(selected,dict) or not RULE.fullmatch(str(selected.get('memoryId','')))
            or not REV.fullmatch(str(selected.get('revision','')))):
        return {'status':'current_practice_unavailable'}
    if complete_section and not REV.fullmatch(str(selected.get('sectionSha256',''))):
        return {'status':'current_practice_unavailable'}
    view = {'memoryId':selected['memoryId'], 'revision':selected['revision'],
            'workerTurn':start['turn'], 'status':'request_unverified'}
    loaded = first_prefix(journal_rows,trace,start,deliveries,reader=reader)
    if loaded is None:
        return view
    location,prefix = loaded
    matches = (practice_section_matches(prefix, selected['sectionSha256']) if complete_section
               else practice_marker(prefix, selected))
    return {**view, **location,
            'status':('verified_in_first_request' if matches else 'current_version_not_verified_in_prefix')}


def practice_section_matches(prefix, expected):
    blocks = (b.strip('\n') for b in prefix.split('\n\n'))
    sections = [b for b in blocks if b.startswith(HEADING+'\n')]
    return len(sections)==1 and hashlib.sha256(sections[0].encode('utf-8')).hexdigest()==expected


def practice_marker(prefix, selected):
    sections = [b for b in prefix.split('\n\n') if b.startswith(HEADING+'\n')]
    marker = f'经验编号：{selected["memoryId"]}。版本：{selected["revision"]}。'
    return len(sections)==1 and any(ln.startswith(marker) for ln in sections[0].splitlines())
