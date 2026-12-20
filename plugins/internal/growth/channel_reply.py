"""Read-only, same-line evidence for an archived direct channel reply attempt."""
from __future__ import annotations

import hashlib
import json
import math
import time

from multi_freehand.runtime import messages
from multi_freehand.runtime.calltrace import Reader
from _shared import worker_receipts

import ending
from adoption import SHA
from check_reply import KEY, calls, content, member
from shared_read import proof as shared_proof

SCOPES = {'lark': 'p2p', 'bili': 'user', 'qq': 'user', 'tieba': 'dm'}
REVIEW = '核验本渠道真实回复'
ARCHIVE_TTL = 24*3600
PENDING_CAP = 256*1024
REVIEW_LIMIT = 32
def review_supported(selected, configured):
    return selected is not None and selected == configured
# One published practice distinguishes receipts, current results, and feedback.
# These choices describe a concrete difference without saving any chat text.
CHANGE = {
    'separated_action_from_receipt': '把实际动作和回执分开说。',
    'withheld_unverified_result': '没有把回执说成当前结果。',
    'withheld_unverified_feedback': '没有把回执说成对方反馈。',
}


def record_args(args):
    if (set(args)!={'deliveryKey','revision','jobId','change'}
            or any(not isinstance(v,str) for v in args.values())
            or not KEY.fullmatch(args['deliveryKey']) or not SHA.fullmatch(args['revision'])
            or not KEY.fullmatch(args['jobId']) or args['change'] not in CHANGE):
        raise ValueError('Specify exact deliveryKey, revision, jobId and a known concrete change')
    return args


def record_review(review, args, proof, at):
    matches = [r for r in proof.get('outputs',[]) if r.get('jobId')==args['jobId']]
    if (proof.get('application')!='needs_review_of_actual_change' or len(matches)!=1
            or proof.get('deliveryKey')!=args['deliveryKey'] or proof.get('revision')!=args['revision']):
        raise ValueError('Original reply and following self-review are not verified for this version and job')
    return {**args,'status':'reviewed_reply_change','memoryId':proof['memoryId'],
            'workerTurn':proof['workerTurn'],'firstRequest':proof['firstRequest'],
            'firstRequestSha256':proof['firstRequestSha256'],
            'replyRequest':matches[0]['request'],'replyRequestSha256':matches[0]['requestSha256'],
            'reviewRequest':proof['reviewRequest'],'reviewRequestSha256':proof['reviewRequestSha256'],
            'reviewDeliveryKey':review['id'],'recordedAt':at,'evidence':'router_queue_accepted',
            'platform':'not_verified','feedback':'unknown'}


def raw_blob(reader, digest):
    value = reader.blobs[digest]
    encoded = json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')
    if hashlib.sha256(encoded).hexdigest()!=digest:
        raise ValueError('Trace blob does not match its digest')
    return value


def clock(value):
    return type(value) in (float,int) and math.isfinite(value) and value>0


def pending_snapshot(path):
    """Read one bounded Router snapshot without exporting pending payloads."""
    try:
        if path.resolve()!=path or not path.is_file():
            return None
        with path.open('rb') as stream:
            raw = stream.read(PENDING_CAP+1)
        if len(raw)>PENDING_CAP:
            return None
        data = json.loads(raw)
        if (not isinstance(data,dict) or type(data.get('version')) is not int or data['version']!=1
                or not isinstance(data.get('requests'),list)
                or any(not isinstance(r,dict) for r in data['requests'])):
            return None
        return data['requests']
    except (OSError,ValueError,TypeError,RuntimeError,RecursionError):
        return None


def router_state(snapshot, reply, *, channel, account, source, target, peer, args, asked, returned):
    """Evidence of a worker report, not platform delivery or a user reply."""
    if snapshot is None:
        return 'snapshot_unavailable'
    matches = [r for r in snapshot if r.get('id')==reply['jobId']]
    if not matches:
        # Success without waiting, failures, expiry and an inbound reply can
        # all remove this entry. Absence never resolves the send result.
        return 'not_in_snapshot_outcome_unknown'
    if len(matches)!=1:
        return 'snapshot_binding_unverified'
    r = matches[0]
    expected = {'kind':'channel','channel':channel,'account':account,'source':source,
                'target':target,'peer':peer,'message':args['message'],
                'description':args.get('description'),'timeout_s':args.get('timeout_s')}
    created,started,sent = r.get('created_at'),r.get('started_at'),r.get('sent_at')
    if (any(r.get(k)!=v for k,v in expected.items()) or not clock(created)
            or not asked-.001 <= created <= returned+.001):
        return 'snapshot_binding_unverified'
    stage = r.get('stage')
    if stage=='queued' and started is None and sent is None:
        return 'queued_at_snapshot'
    if not clock(started) or not created<=started:
        return 'snapshot_binding_unverified'
    if stage=='sending' and sent is None:
        return 'worker_claimed_at_snapshot'
    deadline,timeout = r.get('deadline_at'),r.get('timeout_s')
    if (stage=='sent' and clock(sent) and clock(deadline) and clock(timeout)
            and started<=sent<deadline and math.isclose(created+timeout,deadline,rel_tol=0,abs_tol=.001)):
        return 'worker_reported_ok_at_snapshot'
    return 'snapshot_binding_unverified'


def windows(rows):
    start = None
    for row in rows:
        if row.get('kind')=='turn_start':
            start = row
        elif row.get('kind')=='turn_end':
            if (start and start.get('turn')==row.get('turn') and type(start.get('turn')) is int
                    and type(start.get('ts')) in (float,int) and type(row.get('ts')) in (float,int)
                    and 0<start['ts']<row['ts']):
                yield start,row
            start = None


def one(start, channel, account):
    items = start.get('inputs')
    if not isinstance(items,list) or len(items)!=1 or not isinstance(items[0],dict):
        return None
    entry = items[0]
    source = entry.get('source')
    address = f'channel:{channel}:{account}:'
    if (not isinstance(source,str) or not source.startswith(address) or not source[len(address):]
            or ':' in source[len(address):] or not isinstance(entry.get('id'),str)
            or not KEY.fullmatch(entry['id']) or not isinstance(entry.get('message'),dict)
            or type(entry.get('created_at')) not in (int,float)):
        return None
    return entry,source[len(address):]


def source_window(base, windows_list, starts, channel, account, delivery):
    matching = [(start,end) for start,end in windows_list if any(
        i.get('id')==delivery for i in (start.get('inputs') or []) if isinstance(i,dict))]
    if len(matching)!=1:
        return 'no_unique_closed_turn',None
    start,end = matching[0]
    candidate = one(start,channel,account)
    if not candidate or end.get('status')!='replied':
        return 'not_a_single_completed_channel_input',None
    item,peer = candidate
    if not time.time()-ARCHIVE_TTL < item['created_at'] <= start['ts']:
        return 'outside_archive_retention',None
    status = archive_status(base,channel,account,item,peer,starts)
    return status,(start,end,item) if status=='archived_direct_channel_input' else None


def archive_snapshot(base, channel):
    path = base/channel/'messages.jsonl'
    try:
        def stamp():
            stat = path.stat()
            return (stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns)
        before = stamp()
        if before[2]>256*1024:
            return None
        archive = list(ending.tail(path,256*1024))
        if stamp()!=before:
            return None
    except (OSError,ValueError,RuntimeError):
        return None
    return archive


def archive_match(archive, channel, account, item, peer, starts):
    if archive is None:
        return 'archive_unverified', None
    refs = [r for r in archive if r.get('account')==account and r.get('peer')==peer
            and r.get('scope')==SCOPES[channel] and r.get('delivery') in ('queue','remind','steer')
            and isinstance(r.get('id'),str) and r['id'] and type(r.get('at')) is int
            and abs(r['at']/1000-item['created_at'])<=5 and r.get('raw')==item['message']]
    if len(refs)!=1:
        return 'direct_archive_unverified', None
    matching_event = refs[0]
    possible_owners = 0
    for other in starts:
        for entry in other.get('inputs') or []:
            if (isinstance(entry,dict) and entry.get('source')==item['source']
                    and entry.get('message')==item['message'] and type(entry.get('created_at')) in (int,float)
                    and abs(entry['created_at']-matching_event['at']/1000)<=5):
                possible_owners+=1
    if possible_owners!=1:
        return 'archive_matches_multiple_worker_inputs', None
    return 'archived_direct_channel_input', matching_event



def archive_status(base, channel, account, item, peer, starts):
    return archive_match(archive_snapshot(base, channel), channel, account, item, peer, starts)[0]


def arrival_cue(base, start, rows, channel, account):
    if channel not in SCOPES or not start:
        return ''
    pair = one(start,channel,account)
    if not pair:
        return ''
    item,peer = pair
    if not time.time()-ARCHIVE_TTL < item['created_at'] <= start['ts']:
        return ''
    if archive_status(base,channel,account,item,peer,[r for r in rows if r.get('kind')=='turn_start'])!='archived_direct_channel_input':
        return ''
    return review_cue(item['id'])


def review_cue(delivery):
    return ('## 成长链路：本渠道回复复核入口\n'
            '先按当前实际问题正常回复。仅当当前共享实践确实改变了回复的表达或判断，且原回复已入队，'
            f'才可排一次只给自己的「{REVIEW}」，参数 {json.dumps({"deliveryKey":delivery})}；'
            '续轮用 `growth audit_channel_reply` 按这个编号复核。'
            '等这一轮结束再复核；有实际改动再按选项登记，入队不是平台送达或评价。')


def review_selector(start, owner):
    items = start.get('inputs') if start else None
    if not isinstance(items,list) or len(items)!=1 or not isinstance(items[0],dict):
        return None
    item = items[0]
    body = item.get('message')
    if (item.get('source') != owner or item.get('description') != REVIEW
            or not isinstance(item.get('id'),str) or not KEY.fullmatch(item['id'])
            or not clock(item.get('created_at')) or not clock(start.get('ts'))
            or item['created_at']>start['ts'] or item.get('delivery')!='queue'
            or any(item.get(k) is not None for k in ('timeout_s','expect','attachment','delay_s'))
            or not isinstance(body,dict) or set(body)!={'deliveryKey'}
            or not isinstance(body.get('deliveryKey'),str) or not KEY.fullmatch(body['deliveryKey'])):
        return None
    return item


def parsed_result(reader, q, call_id, response_at, closed_at):
    results = [r for r in reader.tool_results if r.get('call_id')==call_id and r.get('step')==q['step']
               and response_at-.001<=r.get('ts',0)<=closed_at+.001]
    if len(results)!=1:
        return None
    try:
        result = json.loads(raw_blob(reader,results[0]['result']))
        return (result,results[0]['ts'],results[0]['result']) if isinstance(result,dict) else None
    except (KeyError, TypeError,ValueError):
        return None


def verified_review(args, result, q, response_at, owner, review):
    # Bind the original queue tool/result to the actual next envelope, rather
    # than trusting a manually written description or a matching deliveryKey.
    ret,returned,_ = result
    return (args.get('target')==owner and args.get('delivery')=='queue'
            and args.get('description')==REVIEW and args.get('message')==review['message']
            and not any(args.get(k) is not None for k in ('delay_s','timeout_s','expect','attachment'))
            and ret.get('ok') is True and ret.get('delivered')=='agent'
            and ret.get('agent')==owner.split(':',1)[1] and ret.get('id')==review['id']
            and clock(returned) and q['ts']<=response_at and response_at-.001<=review['created_at']<=returned+.001)


def carries_receipt(reader, q, call_id, digest):
    # Verify the actual model input included the real tool output, not similar
    # text quoted in a message. Match native shapes for the three protocols.
    text = raw_blob(reader,digest)
    count = 0
    for key in q['list']:
        item = reader.blobs.get(key)
        if not isinstance(item,dict):
            continue
        if item.get('type')=='function_call_output' and item.get('call_id')==call_id and item.get('output')==text:
            count += 1
        elif item.get('role')=='tool' and item.get('tool_call_id')==call_id and item.get('content')==text:
            count += 1
        elif item.get('role')=='user' and isinstance(item.get('content'),list):
            count += sum(1 for block in item['content'] if isinstance(block,dict) and
                         block.get('type')=='tool_result' and block.get('tool_use_id')==call_id and block.get('content')==text)
    return count==1


def message_calls(reader, q):
    yield from calls(reader,q)
    for item in reader.output(q['n']) or []:
        if not isinstance(item,dict) or item.get('role')!='assistant' or not isinstance(item.get('tool_calls'),list):
            continue
        for call in item['tool_calls']:
            function = call.get('function') if isinstance(call,dict) and call.get('type')=='function' else None
            if isinstance(function,dict) and function.get('name')=='message':
                yield call.get('id'),json.loads(function.get('arguments','{}'))


def audit(base, rows, channel, account, delivery, selected, *, review=None, configured=None):
    out = {'channel':channel,'deliveryKey':delivery,'input':'unverified','context':'unverified',
           'reply':'not_verified','platform':'not_verified','application':'unverified','feedback':'unknown'}
    if channel not in SCOPES:
        return {**out,'reason':'no_direct_channel_adapter'}
    ws = list(windows(rows))
    if delivery is None:
        found = next((entry for start,_ in reversed(ws) if (entry:=one(start,channel,account))),None)
        if not found:
            return {**out,'reason':'no_single_channel_input_in_retained_window'}
        delivery = found[0]['id']
        out['deliveryKey'] = delivery
    status,match = source_window(base,ws,[r for r in rows if r.get('kind')=='turn_start'],channel,account,delivery)
    if match is None:
        return {**out,'reason':status}
    start,end,item = match
    out.update(input=status,workerTurn=start['turn'])
    if not selected:
        return {**out,'reason':'current_practice_unavailable'}
    if review is not None and not review_supported(selected, configured):
        return {**out,'reason':'practice_has_no_change_taxonomy'}
    out.update(selected)
    try:
        trace = base/'trace'
        if trace.resolve()!=trace or any(p.resolve()!=p or not p.is_file() or p.stat().st_size>cap
                for p,cap in ((trace/'requests.jsonl',16*1024*1024),(trace/'blobs.jsonl',192*1024*1024))):
            return {**out,'reason':'trace_scope_or_size_unverified'}
        journal = [r for r in ending.tail(base/'session/log/journal.jsonl',2*1024*1024)
                   if type(r.get('ts')) in (int,float) and start['ts']-.001<=r['ts']<=end['ts']+.001]
        reader = Reader(trace)
        first = shared_proof(journal,trace,start,[item],selected,reader=reader)
        out['context'] = first['status']
        if first['status']!='verified_in_first_request':
            return out
        out.update(firstRequest=first['request'],firstRequestSha256=first['requestSha256'])
        if review is not None and not any(review_cue(delivery) in text.rstrip().split('\n\n') for text in content(
                reader.blobs.get(first['prefixSha256']),{'developer','system','user'})):
            return {**out,'reason':'original_review_entry_not_in_first_request'}
        exact = messages.render_delivery_text({**item,'target':start['agent']})
        jobs = {}
        review_requests = []
        replies_to_peer = 0
        self_review_attempts = 0
        for n,q in reader.requests.items():
            if type(q.get('ts')) not in (int,float) or not start['ts']-.001<=q['ts']<=end['ts']+.001:
                continue
            responses = reader.responses.get(n,[])
            if (len(responses)!=1 or responses[0].get('ok') is not True or responses[0].get('status')!='completed'
                    or not q['ts']<=responses[0].get('ts',0)<=end['ts']+.001):
                continue
            if first['prefixSha256'] not in q['list'] or not member(reader,q,exact):
                continue
            hashes = responses[0].get('output')
            if not isinstance(hashes,list) or any(not isinstance(h,str) for h in hashes):
                continue
            for h in hashes:
                raw_blob(reader,h)
            for call_id,args in message_calls(reader,q):
                if not isinstance(call_id,str) or not call_id or not isinstance(args,dict) or args.get('source')!=start['agent']:
                    continue
                if (review is not None and args.get('target')==start['agent']
                        and args.get('description')==REVIEW):
                    self_review_attempts += 1
                    result = parsed_result(reader,q,call_id,responses[0]['ts'],end['ts'])
                    if result and verified_review(args,result,q,responses[0]['ts'],start['agent'],review):
                        review_requests.append(q)
                if args.get('target')!=item['source']:
                    continue
                replies_to_peer += 1
                payload = args.get('message')
                # B站、QQ、贴吧可优先用载荷内 target，QQ scope 还可切群；
                # 只认证用途明确的纯文本，不把外层地址错当平台目的地。
                keys = {'text','replyTo','scope'} if channel=='qq' else {'text'}
                if (args.get('delivery') not in (None,'send') or args.get('delay_s') is not None
                        or (review is not None and any(args.get(k) is not None for k in ('timeout_s','expect','attachment')))
                        or not isinstance(payload,dict) or set(payload)-keys
                        or not isinstance(payload.get('text'),str) or not payload['text'].strip()
                        or (channel=='qq' and (payload.get('scope') not in (None,'user')
                            or review is not None and 'replyTo' in payload))):
                    continue
                result = parsed_result(reader,q,call_id,responses[0]['ts'],end['ts'])
                if result is None:
                    continue
                ret,returned,digest = result
                if (isinstance(ret,dict) and ret.get('ok') is True and ret.get('accepted') is True and ret.get('queued') is True
                        and ret.get('delivered')=='channel' and ret.get('target')==item['source']
                        and isinstance(ret.get('id'),str) and KEY.fullmatch(ret['id'])):
                    if ret['id'] in jobs:
                        return {**out,'reason':'queue_job_has_multiple_witnesses'}
                    jobs[ret['id']] = ({'request':n,'requestSha256':q['sha'],'jobId':ret['id']},
                                       args,q['ts'],returned,call_id,digest)
        if jobs:
            snapshot = pending_snapshot(base.parents[1]/'runtime/pending-requests.json')
            outputs = []
            for rec,call_args,asked,returned,_,_ in list(jobs.values())[:8]:
                rec['routerState'] = router_state(snapshot,rec,channel=channel,account=account,
                                                 source=start['agent'],target=item['source'],
                                                 peer=item['source'].split(':',3)[3],args=call_args,
                                                 asked=asked,returned=returned)
                # This is separately bound to the exact Router UUID. It is not
                # platform delivery, and lack of an observation is not failure.
                rec['platformAcceptance'] = worker_receipts.lookup(base.parents[1],channel,rec['jobId'],asked)
                outputs.append(rec)
            out.update(reply='router_queue_accepted', outputs=outputs)
        if review is not None:
            # Require one output and a later model request; same-response
            # parallel actions do not demonstrate reply-then-review.
            if (replies_to_peer==self_review_attempts==len(jobs)==len(review_requests)==1
                    and end['ts']<=review['_workStart']
                    and start['ts']<=review['created_at']<=end['ts']
                    and next(iter(jobs.values()))[0]['request']<review_requests[0]['n']
                    and next(iter(jobs.values()))[3]<=review_requests[0]['ts']
                    and SHA.fullmatch(str(review_requests[0].get('sha','')))
                    and carries_receipt(reader,review_requests[0],*next(iter(jobs.values()))[4:])):
                out.update(reviewRequest=review_requests[0]['n'],reviewRequestSha256=review_requests[0]['sha'],
                           application='needs_review_of_actual_change')
            else:
                out['reason'] = 'original_reply_then_self_review_unverified'
        return out
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,RecursionError):
        return {**out,'reason':'request_trace_unverified'}
