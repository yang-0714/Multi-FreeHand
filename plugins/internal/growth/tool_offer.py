"""Read only tool declarations from timestamp-bound, digest-checked native frames."""
from __future__ import annotations

import math

import ending


UNKNOWN = {'status': 'unverified'}
OLDER_FRAME_WINDOW = 64 * 1024 * 1024


def declaration(frame, key):
    # Recognize only native OpenAI Responses and the observed messages forms.
    # Omitted tool_choice describes what was sent, not provider defaults.
    if key not in ('input', 'messages') or frame.get(key) != '<items>':
        return None
    tools = frame.get('tools', [])
    if not isinstance(tools, list) or len(tools)>128:
        return None
    names = set()
    for entry in tools:
        if not isinstance(entry, dict):
            return None
        kind = entry.get('type')
        name = entry.get('name')
        if key=='messages' and kind=='function' and isinstance(entry.get('function'), dict):
            name = entry['function'].get('name')
        elif kind!='function' and not (key=='messages' and kind is None):
            return None
        if not isinstance(name, str) or not name or name in names:
            return None
        names.add(name)
    choice = frame.get('tool_choice')
    selected = None
    if 'tool_choice' not in frame:
        mode = 'unspecified'
    elif isinstance(choice,str) and choice in ('none','auto','required'):
        mode = choice
    elif key=='messages' and isinstance(choice,dict) and set(choice)<= {'type','disable_parallel_tool_use'}:
        kind = choice.get('type')
        mode = ({'any':'required','auto':'auto','none':'none'}.get(kind)
                if isinstance(kind,str) and type(choice.get('disable_parallel_tool_use',False)) is bool else None)
    elif isinstance(choice,dict) and ((key=='input' and set(choice)=={'type','name'} and choice['type']=='function')
            or (key=='messages' and set(choice)=={'type','name'} and choice['type']=='tool')):
        mode, selected = 'specific_tool', choice['name']
    elif (key=='messages' and isinstance(choice,dict) and set(choice)=={'type','function'}
          and choice['type']=='function' and isinstance(choice['function'],dict)
          and set(choice['function'])=={'name'} and isinstance(choice['function']['name'],str)
          and choice['function']['name']):
        mode, selected = 'specific_tool', choice['function']['name']
    else:
        return None
    if (mode is None or mode=='required' and not tools
            or mode=='specific_tool' and (not isinstance(selected,str) or selected not in names)):
        return None
    return {'status':'verified_frame','declaredTools':len(tools),'toolChoice':mode}


def read(trace, start, end, ending_view, *, older_frames=False):
    """First native attempt vs last bounded request, never export a definition or item."""
    unverified = {'status':'request_binding_unverified'}
    if type(ending_view.get('modelRequest')) is not int or type(ending_view.get('modelStep')) is not int:
        return unverified
    try:
        beginning, finished = round(start['ts'],3), round(end['ts'],3)
        reqs, responses, attempts = {}, {}, []
        path = trace/'requests.jsonl'
        full = path.stat().st_size <= ending.LIMIT
        anchored = False
        for i, row in enumerate(ending.tail(path,ending.LIMIT)):
            kind, n, stamp = row.get('kind'),row.get('n'),row.get('ts')
            if kind not in ('request','response'):
                continue
            if type(n) is not int or n<1 or type(stamp) not in (float,int) or not math.isfinite(stamp):
                return unverified
            if kind=='response' and beginning<=stamp<=finished and n not in reqs:
                return unverified
            (reqs if kind=='request' else responses).setdefault(n,[]).append(row)
            if kind=='request':
                anchored |= stamp < beginning or full and i==0 and n==1
            if kind=='request' and beginning<=stamp<=finished:
                attempts.append(row)
        if (not anchored or not attempts or attempts[-1]['n']!=ending_view['modelRequest']
                or attempts[-1].get('step')!=ending_view['modelStep']
                or any(a['n']>=b['n'] or a['ts']>=b['ts'] for a,b in zip(attempts,attempts[1:]))):
            return unverified
        checks = {}
        for label, q in (('firstAttempt',attempts[0]),('lastAttempt',attempts[-1])):
            n, step, h = q['n'],q.get('step'),q.get('frame')
            pairs = responses.get(n,[])
            if (type(step) is not int or step<1 or len(reqs[n])!=1 or len(pairs)!=1
                    or not q['ts']<=pairs[0]['ts']<=finished or type(pairs[0].get('ok')) is not bool
                    or not isinstance(h,str) or not ending.SHA.fullmatch(h)):
                return unverified
            checks[label] = (q,h,pairs[0])
        last = checks['lastAttempt'][2]
        failed = ending_view['finalOutput']=='provider_rate_limit_no_output'
        if last['ok'] == failed or (not failed and last.get('status')!='completed'):
            return unverified
        frames = ending.trace_blobs(trace/'blobs.jsonl',{h for _,h,_ in checks.values()},
                                    scan_window=OLDER_FRAME_WINDOW if older_frames else None)
        result = {}
        for label,(q,h,ret) in checks.items():
            metadata = declaration(frames.get(h,{}),q.get('key')) or UNKNOWN
            result[label] = {'modelRequest':q['n'],'modelStep':q['step'],
                             'nativeSuccess':ret['ok'],**metadata}
        return {'status':'bound_to_turn',**result}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,RecursionError,RuntimeError):
        return unverified
