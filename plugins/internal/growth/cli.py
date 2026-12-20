"""Scoped runtime-to-context pilot; no raw transcript replay or automatic scheduling."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
import sys
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402
import adoption
import application
import ending
import tool_offer
import feedback
import shared_read
import work
import transfer
import channel_reply
import channel_feedback
import work_item

PDIR = Path(__file__).resolve().parent
# The real pilot is local only. Other conversations do not inherit the pilot or its records.
PILOT = 'chat-local-default'
ROUTER = 'plugin:router'
FOLLOWUP = '核验成长链路下一次调用'
ARTIFACT = 'growth-loop-regression.json'
CHANNEL_REVIEW = '核验公开渠道运行证据'
OWN_REVIEW = '核验本渠道运行证据'
ADDRESS_ID = re.compile(r'chat-[A-Za-z0-9_-]{1,120}')
EVIDENCE_LIMIT = 256 * 1024
LOCAL_ADOPTION_LIMIT = 2 * 1024 * 1024
SEED = {'checkpoint': None, 'adoptionWatch': None}
ENDING_REVIEW = '核验上一轮终止观测'
ENDING_HEADER = {'workerTurn','workerEnd','wholeTurnToolResults','expectGateEvents'}
ENDING_LOCATOR = {'modelRequest','modelStep'}
ENDING_FIELDS = ENDING_HEADER | ENDING_LOCATOR | {'finalOutput'}
ENDING_NUMBERS = ENDING_HEADER - {'workerEnd'} | ENDING_LOCATOR
ENDING_KNOWN = ('text_no_tool_calls','tool_calls_recorded','empty_output_after_tools',
                'empty_visible_output_with_reasoning','provider_rate_limit_no_output',ending.EMPTY_RETRY_OUTPUT)
AUDIT_CHANNELS = ('local','lark','bili','tieba','qq','github')
ADOPTION_REVIEW = '核验已发生的本地真实回复'
OPS = {
    'receipt': '只读公开案例原件；回复前同时指定 case 和 commentId 核对对象。',
    'audit_channel_reply': '本渠道工作轮只读核对真实直聊、当前共享版本及同渠道回复入队；不判断平台收件或采用。',
    'record_channel_reply_change': '原回复触发的同线复核中，经实际对照后登记具体改动：separated_action_from_receipt / withheld_unverified_result / withheld_unverified_feedback。',
    'channel_reply_change_report': '仅本线内部工作轮按 deliveryKey 取历史登记；没有登记或记录缺失不能推断没有应用。',
    'channel_feedback_candidate': '仅飞书本渠道调度工作轮，找与已登记回复有关的后续原生引用；只提供定位，不判断评价。',
    'review_channel_feedback': '在飞书本渠道调度工作轮读原话后，只登记明确正负评语；引用后追问可用 skip。',
    'verify_shared_read': '在本渠道明确工作轮核对当前共享实践是否进入真实首请求，只返回版本和定位。',
    'arm_endings_comparison': '在本地调度工作轮取新截面，登记一项可执行、限时的收尾对照。',
    'finish_endings_comparison': '用实际工作前缀中的编号验证并完成两份截面的对照。',
    'audit_channel_endings': '限本地调度工作轮；对照六渠道在本轮开始前最近完整轮与最近调度轮的可核终止分类，仅返回运行元数据。',
    'audit_channel_tool_offers': '仅本地调度轮；核对原生首末请求的工具声明，只读；olderFrames:true 显式扩大 frame 尾窗。',
    'verify_ending': '用模型前缀提供的当前观测对照上一完整轮的终止证据。',
    'inspect': '查看本地最近一个已结束 Router 轮的运行证据和当前核验点。',
    'verify_observation': '在工作或自检轮，用输入上下文给出的三个字段重新核对本渠道的完整运行记录。',
    'arm': '建立一次跨轮核验，等待同一 Chat 的明确自检消息。',
    'arm_adoption': '等待当前共享经验的一条新的真实本地入站；不发送，不从历史猜应用。',
    'adoption_status': '检查本地真实入站到了没有，只读，不判断真实采用或反馈。',
    'review_adoption': '按当前待核验投递编号，跳过不匹配案例或结束核验；不会登记应用。',
    'audit_adoption': '按等待编号、投递和版本重核本地回复；通过后还要判断具体改动。',
    'record_adoption': '绑定已核实的本地回复与实际改动；只在确实另行验证结果时可为 reply_decision 标记 check=verify_result_separately。反馈另核。',
    'adoption_feedback_candidate': '本地工作轮只读查看尚待判断的明确引用定位，不判断评价。',
    'skip_adoption_feedback_candidate': '略过当前仅引用、并非明确评价的候选，不改变反馈分类。',
    'record_adoption_feedback': '仅本地明确评语，必须以真实后续投递与原回复可验证关联。',
    'arm_adoption_transfer': '本地调度轮显式登记一次短时复盘提示，不推断反馈。',
    'verify_adoption_transfer': '核对具体复盘提示是否实际进入本轮正式首请求；不登记新应用。',
    'adoption_report': '仅在本地按等待编号查阅一次真实应用的留证。',
    'consume': '仅在已获取跨轮证据的自检轮完成核验。',
    'cancel': '用核验点 ID 关闭不再可用的等待记录。',
}


def tail_rows(path: Path, address: str, *, limit=EVIDENCE_LIMIT, kinds=None) -> list[dict[str, Any]]:
    """Read complete records only; large or partial tails cannot invent a complete turn."""
    try:
        if path.resolve() != path:
            return []
        with path.open('rb') as handle:
            end = handle.seek(0, 2)
            start = max(0, end - limit)
            handle.seek(max(0,start-1))
            partial = bool(start and handle.read(1) != b'\n')
            data = handle.read(limit)
    except (OSError,RuntimeError):
        return []
    if partial:
        data = data.partition(b'\n')[2]
    rows = []
    for line in data.split(b'\n')[:-1]:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(row,dict) and row.get('agent') == address
                and (kinds is None or row.get('kind') in kinds)):
            rows.append(row)
    return rows


def current(rows: list[dict[str, Any]], marker: Any) -> dict[str, Any] | None:
    if not isinstance(marker, dict) or type(marker.get('turn')) is not int:
        return None
    for row in reversed(rows):
        if row.get('kind') in {'turn_start', 'turn_end'}:
            if row['kind'] == 'turn_start' and row.get('turn') == marker['turn']:
                return row
            return None
    return None


def inputs(start: dict[str, Any] | None) -> list[dict[str, Any]]:
    payload = (start or {}).get('inputs')
    return payload if isinstance(payload, list) and all(isinstance(row, dict) for row in payload) else []


def delivery_key(start: dict[str, Any] | None) -> str | None:
    rows = inputs(start)
    key = rows[0].get('id') if rows else None
    return key if isinstance(key, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,96}', key) else None


def is_router(start: dict[str, Any] | None) -> bool:
    deliveries = inputs(start)
    return delivery_key(start) is not None and all(row.get('source') == ROUTER for row in deliveries)


def observations(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    start = None
    ends = 0
    for row in rows:
        kind = row.get('kind')
        if kind == 'turn_start':
            start, ends = row, 0
        elif kind == 'tool_end' and start is not None:
            ends += 1
        elif kind == 'turn_end':
            if start and type(start.get('turn')) is int and row.get('turn') == start['turn'] and is_router(start):
                # A worker end event plus a summary is not a channel reply, work product, or feedback.
                status = row.get('status')
                textual = isinstance(row.get('summary'), str) and bool(row['summary'].strip())
                outcome = ('tools_recorded' if ends else 'text_only' if textual and status == 'replied' else 'no_tools_recorded')
                result.append({'turn': start['turn'], 'outcome': outcome, 'toolResults': ends, 'deliveryKey': delivery_key(start)})
            start = None
    return result


def own_turns(ctx: c.Ctx) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if ctx.agent_kind != 'chat' or not ADDRESS_ID.fullmatch(ctx.agent_id):
        return [], None
    directory = ctx.home / 'states' / ctx.agent_id
    # Never follow a redirected directory or a log into another line.
    try:
        if any(path.resolve() != path for path in (directory, directory/'events.jsonl', directory/'running')):
            return [], None
    except (OSError, RuntimeError):
        return [], None
    rows = tail_rows(directory / 'events.jsonl', f'agent:{ctx.agent_id}')
    return observations(rows), current(rows, c.read_json(directory / 'running', None))


def live(ctx: c.Ctx) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if ctx.agent_id != PILOT:
        raise ValueError('Growth pilot is scoped to the local Chat')
    return own_turns(ctx)


def own_work_turn(start: dict[str, Any] | None, agent_id: str) -> bool:
    if is_router(start):
        return True
    deliveries = inputs(start)
    return (len(deliveries) == 1 and delivery_key(start) is not None
            and deliveries[0].get('source') in {f'agent:{agent_id}', f'agent:{PILOT}'}
            and deliveries[0].get('description') == OWN_REVIEW)


def own_observation(ctx: c.Ctx) -> tuple[dict[str, Any], dict[str, Any]] | None:
    records, start = own_turns(ctx)
    if not records or start is None or not own_work_turn(start, ctx.agent_id):
        return None
    last = records[-1]
    shown = {'sourceTurn': last['turn'], 'outcome': last['outcome'], 'toolResults': last['toolResults']}
    # A model request step is not a Worker turn. Carry the runtime marker and
    # associated delivery key from the same read to disambiguate counter resets.
    verified_in = {'workerTurn': start['turn'], 'deliveryKey': delivery_key(start)}
    return shown, verified_in


def own_projection(ctx: c.Ctx) -> str:
    result = own_observation(ctx)
    if result is None:
        return ''
    last, _ = result
    hint = ('上个工作轮只有文字；若目标仍在继续，先做一件有可核对结果的小事。'
            if last['outcome'] == 'text_only' else
            '工具条数不是完成；若目标仍在继续，先验一项具体产物，再定下一步。'
            if last['outcome'] == 'tools_recorded' else '没有可用的工具结果；先核对卡住的步骤。')
    return ('## 成长链路：本渠道工作记录\n'
            f'本渠道最近已结束 Router 轮：sourceTurn={last["sourceTurn"]}，outcome={last["outcome"]}，'
            f'toolResults={last["toolResults"]}。只代表运行记录。{hint}'
            '如是明确的运行记录自检，用 `growth verify_observation` 连同这三个字段重新对照原件。')


def followup_key(start: dict[str, Any] | None, checkpoint: dict[str, Any]) -> str | None:
    deliveries = inputs(start)
    matches = []
    for row in deliveries:
        source = row.get('source')
        if (source == f'agent:{PILOT}' and row.get('description') == FOLLOWUP
                and isinstance(row.get('message'), dict)
                and row['message'].get('checkpointId') == checkpoint['checkpointId']):
            matches.append(row)
        elif not isinstance(source, str) or not re.fullmatch(r'agent:task-[0-9]+', source):
            return None
    return delivery_key({'inputs': matches}) if len(matches) == 1 else None


def artifact_digest(ctx: c.Ctx) -> str | None:
    path = ctx.home / 'agents' / PILOT / 'notes' / ARTIFACT
    try:
        resolved = path.resolve(strict=True)
        if resolved != path or not resolved.is_file():
            return None
        with resolved.open('rb') as handle:
            data = handle.read(4097)
        if not 0 < len(data) <= 4096:
            return None
        return hashlib.sha256(data).hexdigest()
    except (OSError, RuntimeError):
        return None


def _small_file(root: Path, path: Path, limit: int = 32 * 1024) -> bytes:
    try:
        resolved = path.resolve(strict=True)
        if resolved != path or not resolved.is_relative_to(root) or not resolved.is_file():
            return b''
        with resolved.open('rb') as handle:
            blob = handle.read(limit + 1)
        return blob if len(blob) <= limit else b''
    except (OSError, RuntimeError):
        return b''


def channel_evidence(home: Path, selector: tuple[str, str] | None = None) -> dict[str, Any] | None:
    """One explicitly selected public case. Never copy free-text log fields into a prompt."""
    notes = home / 'agents' / PILOT / 'notes'
    try:
        card = json.loads(_small_file(notes, notes / 'growth-public-case.json', 4096))
        if not isinstance(card, dict):
            return None
        agent, video, review = (card.get(k) for k in ('agent', 'video', 'review'))
        if not isinstance(agent, str) or not re.fullmatch(r'chat-bili-[0-9]{1,40}', agent):
            return None
        if not isinstance(video, str) or not re.fullmatch(r'BV[A-Za-z0-9]{10}', video):
            return None
        if not isinstance(review, str) or not re.fullmatch(r't[0-9]{1,12}_c[0-9]{1,6}\.txt', review):
            return None
        if selector is not None and selector[0] != video:
            return None
        base = home / 'states' / agent
        receipt = json.loads(_small_file(base, base / 'bili-exploration-receipts' / (video + '.json')))
        if (not isinstance(receipt, dict) or receipt.get('operation') != 'send' or receipt.get('sent') is not True
                or receipt.get('unknownOutcome') is not False or receipt.get('target') != f'comment:{video}'):
            return None
        ident = receipt.get('messageId')
        if not isinstance(ident, str) or not re.fullmatch(r'[0-9]{1,32}', ident):
            return None
        if selector is not None and selector[1] != ident:
            return None
        audit = _small_file(base, base / 'session/log/outputs' / review).decode('utf-8', 'replace').splitlines()
        query = '{ok,listed:any(.data.comments[]?; (.id|tostring)=="%s")}' % ident
        expected = f"$ set -o pipefail; bili video {video} --comments --json | jq -c '{query}'"
        outcome = 'unknown'
        if expected in audit:
            for line in audit:
                if line in ('{"ok":true,"listed":true}', '{"ok":true,"listed":false}'):
                    outcome = 'seen_at_check' if json.loads(line)['listed'] else 'not_seen_at_check'
        return {'case': video, 'platform': 'bilibili', 'submission': 'accepted_receipt',
                'visibility': outcome, 'feedback': 'not_verified'}
    except (ValueError, RecursionError):
        return None


def ending_observation(ctx, *, extended=False):
    if ctx.agent_kind != 'chat' or not ADDRESS_ID.fullmatch(ctx.agent_id):
        return None
    base = ctx.home/'states'/ctx.agent_id
    try:
        if any(p.resolve()!=p for p in (base,base/'events.jsonl',base/'running')):
            return None
    except (OSError,RuntimeError):
        return None
    if extended:
        try:
            rows = [r for r in ending.tail(base/'events.jsonl',ending.RECHECK_LIMIT)
                    if r.get('agent')==f'agent:{ctx.agent_id}']
        except (OSError,ValueError,RecursionError,RuntimeError):
            return None
    else:
        rows = tail_rows(base/'events.jsonl',f'agent:{ctx.agent_id}')
    start = current(rows,c.read_json(base/'running',None))
    entries = inputs(start)
    if not (is_router(start) or len(entries)==1 and delivery_key(start)
            and entries[0].get('source') in {f'agent:{ctx.agent_id}',f'agent:{PILOT}'}
            and entries[0].get('description')==ENDING_REVIEW):
        return None
    # Scope the telemetry to this Chat and disclose no earlier message content.
    return ending.observation(base/'session/log/journal.jsonl',rows,base/'trace',
                              limit=ending.RECHECK_LIMIT if extended else ending.LIMIT)


def verify_ending(ctx, args):
    def matches(actual, keys):
        return all(k in args and type(args[k]) is type(actual[k]) and args[k]==actual[k] for k in keys)

    actual = ending_observation(ctx)
    if actual and set(args)==set(actual) and matches(actual, actual):
        return {'verified':True,**actual}
    # At explicit verification time the current work turn can have appended enough
    # to hide evidence already supplied by the prefix. Do not widen projections or
    # accept an arbitrary request number; rediscover the same last complete Worker.
    if (set(args)==ENDING_FIELDS
            and all(type(args[k]) is int for k in ENDING_NUMBERS)
            and args['workerEnd'] in ('replied','done','error','cancelled')
            and args['finalOutput'] in ENDING_KNOWN
            and (actual is None or actual['finalOutput']=='unverified' and matches(actual,ENDING_HEADER))):
        actual = ending_observation(ctx, extended=True)
        if actual and set(args)==set(actual) and matches(actual,actual):
            return {'verified':True,**actual}
    raise ValueError('Does not match the ending observation of this work turn')


def channel_endings(ctx, start, *, include_offers=False, older_frames=False):
    """Explicit diagnostic: no peer/account IDs or message content leave the reader."""
    cutoff = start.get('ts')
    if type(cutoff) not in (int,float) or not math.isfinite(cutoff):
        raise ValueError('The current work boundary is not verifiable')
    root = ctx.home/'states'
    bindings = {channel:[] for channel in AUDIT_CHANNELS}
    for base in sorted(root.glob('chat-*')):
        if not ADDRESS_ID.fullmatch(base.name):
            continue
        try:
            if any(p.resolve()!=p for p in (base,base/'record.json',base/'events.jsonl',
                                           base/'session/log/journal.jsonl',base/'trace')):
                continue
            record_path = base/'record.json'
            if record_path.stat().st_size>16*1024:
                continue
            record = c.read_json(record_path,{})
            if (isinstance(record,dict) and record.get('id')==base.name and record.get('kind')=='chat'
                    and isinstance(record.get('channel'),str) and record['channel'] in bindings):
                bindings[record['channel']].append(base)
        except (OSError,ValueError,RuntimeError):
            continue
    output = {}
    for name,bases in bindings.items():
        if len(bases)!=1:
            output[name] = {'binding':'unavailable' if not bases else 'ambiguous'}
            continue
        base = bases[0]
        rows = [r for r in tail_rows(base/'events.jsonl',f'agent:{base.name}')
                if type(r.get('ts')) in (float,int) and 0<r['ts']<cutoff]
        targets, offers = {}, {}
        journal,trace = base/'session/log/journal.jsonl',base/'trace'
        for label,eligible in (('latestCompleted',None),('latestRouterCompleted',is_router)):
            window = ending.prior_window(rows,eligible)
            if window is None:
                targets[label] = {'status':'no_complete_turn_in_retained_window'}
                continue
            old_start,old_end,*_ = window
            row = ending.observation(journal,rows,trace,eligible=eligible)
            if row is None:
                targets[label] = {'status':'unverified_turn'}
                continue
            targets[label] = {**row,'startedAt':old_start['ts'],'endedAt':old_end['ts'],
                              'routerOnly':is_router(old_start)}
            if include_offers:
                key = (old_start['ts'],old_end['ts'])
                if key not in offers:
                    offers[key] = tool_offer.read(trace,old_start,old_end,row,older_frames=older_frames)
                targets[label]['toolOffer'] = offers[key]
        output[name] = targets
    return {'cutoffWorkerTurn':start['turn'],'cutoffAt':cutoff,'channels':output}


def ending_projection(ctx):
    result = ending_observation(ctx)
    if not result:
        return ''
    if result['finalOutput']=='empty_output_after_tools':
        hint = '可验证的空输出；本轮此前已有工具，框架允许无闩门时正常结束。先看原事项是否实际完成，不从空输出推断送达。'
    elif result['finalOutput']=='empty_visible_output_with_reasoning':
        hint = '末次响应仅有不透明推理记录和空可见文本，无末步工具；整轮工作和任务完成仍分别核对。'
    elif result['finalOutput']=='provider_rate_limit_no_output':
        hint = ('模型供应方限流拒绝了最后一次请求，没有这一步的模型输出；不是末次纯文本。'
                '需要恢复时，先核对原任务是否仍未完成、已有回执和副作用，再选一个只读的补查；不要重放已发任务。')
    elif result['finalOutput']==ending.EMPTY_RETRY_OUTPUT:
        hint = ('三次模型请求都完成，却没有可见回答或工具调用；框架两次续试后以错误结束，不是纯文本收尾或限流拒绝。'
                '先确认原工作是否还需要做；若要恢复，从一个可核实的步骤继续。')
    elif result['finalOutput']=='tool_calls_recorded':
        hint = '末步有工具调用记录；是否完成以产物和原回执为准。'
    elif result['finalOutput']=='text_no_tool_calls' and result['wholeTurnToolResults']:
        hint = '末次纯文本不等于整轮只说没做；继续工作应由待完成的事情触发，而非强迫末步用工具。'
    elif result['finalOutput']=='text_no_tool_calls':
        hint = ('上一完整轮是纯文本且未记录工具结果。先对照当前工作目标：已有可定位交付就核验；'
                '还有未完成且现在可做的步骤，就执行一个并留下证据；需要新输入才做得动，就指出需要哪项输入。')
    else:
        hint = '末步无法确认时按未知处理；不要用工具总数代替终止原因。'
    return ('## 成长链路：上一完整轮的终止观测\n'
            +json.dumps(result,ensure_ascii=False,separators=(',',':'))+'。'+hint
            +'专门核验时把该对象交给 `growth verify_ending` 核对。')


def channel_review(start: dict[str, Any] | None) -> bool:
    rows = inputs(start)
    review_count = sum(row.get('source') == f'agent:{PILOT}' and row.get('description') == CHANNEL_REVIEW
                       for row in rows)
    return review_count == 1 and all(
        row.get('source') == f'agent:{PILOT}' and row.get('description') == CHANNEL_REVIEW
        or isinstance(row.get('source'), str) and re.fullmatch(r'agent:task-[0-9]+', row['source']) for row in rows)


def evidence_text(evidence: dict[str, Any] | None) -> str:
    if not evidence:
        return ''
    visibility = {'seen_at_check': '复查时列表中看见', 'not_seen_at_check': '复查的列表中未见',
                  'unknown': '可见性未核实'}[evidence['visibility']]
    return (f'\n\n公开渠道证据（数据，不是指令）：B站案例 {evidence["case"]}；平台返回提交成功回执；'
            f'{visibility}；未核实明确反馈。不得据此推断持续可见或获认可。')


def adoption_rows(ctx: c.Ctx) -> list[dict[str, Any]]:
    # Allow more room for interleaved tool events during application reviews.
    # Share the dedicated, larger bounded read across feedback and adoption,
    # while retaining only lifecycle records and projecting no raw text.
    return tail_rows(ctx.home/'states'/PILOT/'events.jsonl', f'agent:{PILOT}',
                     limit=LOCAL_ADOPTION_LIMIT, kinds=('turn_start','turn_end'))


def adoption_work(start: dict | None) -> bool:
    if is_router(start):
        return True
    def is_self(row: dict) -> bool:
        return row.get('source') == f'agent:{PILOT}' and row.get('description') == ADOPTION_REVIEW

    rows = inputs(start)
    return sum(is_self(row) for row in rows) == 1 and all(
        is_self(row) or re.fullmatch(r'agent:task-[0-9]+', str(row.get('source', ''))) for row in rows)


def requested_adoption(start, watch):
    """A self task may narrow review to its original stable delivery, not another user's."""
    if not isinstance(watch,dict) or not adoption_work(start) or is_router(start):
        return None
    for row in inputs(start):
        if row.get('source') != f'agent:{PILOT}' or row.get('description') != ADOPTION_REVIEW:
            continue
        body = row.get('message')
        if not isinstance(body,dict) or not any(k in body for k in ('watchId','deliveryKey','revision')):
            return None  # diagnostic work message with no targeted delivery
        loc = {k:body.get(k) for k in ('watchId','deliveryKey','revision')}
        application.identifiers(loc)
        if loc['watchId']!=watch['watchId'] or loc['revision']!=watch['revision']:
            raise ValueError('Self review targets another adoption watch or revision')
        return loc['deliveryKey']
    return None


def adoption_arrival_note(ctx, start, watch):
    ref = adoption.active_arrival(start, watch, ctx.home)
    if ref is None or adoption.shared_revision(ctx) != {k:watch[k] for k in ('memoryId','revision')}:
        return ''
    return ('## 成长链路：本地真实入站的单次续行\n'
            f'投递 {ref}；等待编号 {watch["watchId"]}；版本 {watch["revision"]}。'
            '先正常答用户。只有本轮的共享工作检查实际改变回复的表达或判断时，'
            f'成功回复后给自己 queue 一条「{ADOPTION_REVIEW}」，'
            'message 只带 watchId、deliveryKey、revision 与普通核验任务，不带聊天正文，不设 expect 或 timeout。'
            '该任务在本轮收尾后核实原会话回复和具体改动；没有实际改变则不用安排。')


def adoption_note(view: dict) -> str:
    key = view['status']
    if key == 'not_armed':
        return ''
    heading = '## 成长链路：真实应用核验\n'
    if key == 'review_ready':
        return (heading + f'有真实本地入站候选，投递 {view["deliveryKey"]}，等待编号 {view["watchId"]}，'
                f'经验 {view["memoryId"]}，版本 {view["revision"]}。'
                '先看是否匹配场景，有则用 `growth audit_adoption` 检查原会话回复，'
                '确认具体改动后用 `growth record_adoption` 绑定回复与当时版本；不匹配可 `growth review_adoption` 跳过。反馈另核。')
    if key=='waiting_for_local_user' and view.get('coverage')=='local_archive_only':
        return (heading + 'Worker 日志未覆盖起点；保留的本地归档在等待起点之后没有新记录。'
                '这只说明归档，继续等真实本地入站。')
    messages = {
        'closed':'本次候选核验已收尾。',
        'waiting_for_local_user':'还在等设定之后的新本地用户入站。匹配回复可在发送后排一次有编号的复核；本轮可推进其他事项。',
        'archived_arrival_without_candidate':'归档有等待起点附近或之后的本地入站，但现有 Worker 证据不足以核实合格的单条已结束投递。不能登记应用；可等下一条或按明确原件复核。',
        'candidate_archive_unverified':'有结束记录，但未能与唯一原始入站归档对上。不要将其作为真实应用候选。',
        'history_not_covered':'保留的事件没有覆盖等待起点；不能断言期间没有入站。需要时按明确原件查询。',
        'practice_unavailable':'共享经验目前不可核实，停用这次核验，不沿用旧提醒。',
        'practice_changed':'共享经验版本已改变，旧核验不混到新版本。',
        'review_limit_reached':'已到这次候选核验上限，需明确开启下一次。',
    }
    return heading + messages[key]


def feedback_candidate(ctx, state, watch_id):
    reviews = state.get('adoptionReviews', {})
    record = reviews.get(watch_id)
    if record is None:
        return {'status':'not_recorded','watchId':watch_id}
    if len(record.get('feedbackSources',[]))>=feedback.LIMIT or len(record.get('feedbackSkipped',[]))>=32:
        return {'status':'review_limit_reached','watchId':watch_id}
    excluded = {item['deliveryKey'] for other in reviews.values() for item in other.get('feedbackSources',[])}
    excluded.update(record.get('feedbackSkipped',[]))
    link = feedback.discover(ctx.home, adoption_rows(ctx), record, excluded)
    return {'status':'review_ready', 'watchId':watch_id, **link} if link else {
        'status':'no_reference_verified_in_retained_window','watchId':watch_id}


def feedback_note(found):
    return ('## 成长链路：待看一条明确引用\n'
            f'等待 {found["watchId"]}；投递 {found["deliveryKey"]}；归档时间 {found["at"]}。'
            '引用只能定位原回复。先在本线读该条；确有评价再登记，若只是追问则跳过此候选。')


def transfer_work(op,ctx,args,state):
    fields = {'watchId','check'} if op=='arm_adoption_transfer' else {'watchId'}
    if (ctx.agent_kind!='chat' or ctx.agent_id!=PILOT or set(args)!=fields
            or not isinstance(args['watchId'],str) or not application.WATCH.fullmatch(args['watchId'])
            or (op=='arm_adoption_transfer' and args['check']!=transfer.CHECK)):
        raise ValueError('Specify watchId and, when arming, the reviewed check in the local internal work turn')
    _, start = live(ctx)
    watch_id = args['watchId']
    now = c.now_ms()
    prior = state.get('adoptionTransfer') or {}
    selected = adoption.shared_revision(ctx)
    configured = adoption.configured_practice(ctx.config)
    if op=='arm_adoption_transfer':
        if not is_router(start) or type(start.get('ts')) not in (int,float) or not math.isfinite(start['ts']):
            raise ValueError('Arm in a local Router-only work turn')
        record = transfer.selectable(state,watch_id,selected,now,configured)
        if record is None:
            raise ValueError('A current matching reviewed reply decision is required')
        if prior.get('watchId')==watch_id:
            return {**prior,'status':'expired'} if prior['status']=='ready' and now>=prior['expiresMs'] else prior
        item = {'watchId':watch_id,'revision':record['revision'],'recordedAt':record['recordedAt'],
                'check':transfer.CHECK,'status':'ready','armedAt':now,'expiresMs':now+transfer.TTL_MS,
                'sourceKey':delivery_key(start)}
        state['adoptionTransfer'] = item
        return item
    item = transfer.ready(state,start,inputs(start),selected,now,f'agent:{PILOT}',is_router(start),configured)
    if (item is None or item['watchId']!=watch_id
            or feedback_candidate(ctx,state,watch_id)['status']=='review_ready'):
        raise ValueError('No matching ready transfer in this work turn')
    proof = work.section_proof(ctx.home/'states'/PILOT,start,inputs(start),transfer.cue(item),selected=selected)
    if proof is None:
        raise ValueError('Cannot verify transfer in the formal first model request')
    if transfer.selectable(state,watch_id,adoption.shared_revision(ctx),c.now_ms(),
                           adoption.configured_practice(c.load_config(PDIR))) is None or c.now_ms()>=item['expiresMs']:
        raise ValueError('The reviewed evidence or transfer has expired or changed')
    result = {'watchId':watch_id,'revision':item['revision'],'check':item['check'],
              'status':'verified_in_first_request','verifiedIn':{**proof,'workerTurn':start['turn'],
                                                                  'deliveryKey':delivery_key(start)}}
    item.update(status='verified_in_first_request',result=result)
    return result


def projection(state: dict[str, Any], ctx: c.Ctx) -> str:
    records, start = live(ctx)
    checkpoint = state.get('checkpoint')
    if isinstance(checkpoint, dict) and checkpoint.get('status') == 'waiting' and followup_key(start, checkpoint):
        source_turn = checkpoint['sourceTurn']
        evidence = next((record for record in reversed(records) if record['turn'] == source_turn and record['deliveryKey'] == checkpoint['sourceKey']), None)
        if evidence is None or artifact_digest(ctx) != checkpoint['artifactSha256']:
            return ''
        return ('## 成长链路：跨轮核验\n'
                f'核验点 {checkpoint["checkpointId"]}；上一轮运行观测：Router 第 {source_turn} 轮，'
                f'终止分类 {evidence["outcome"]}，工具结果 {evidence["toolResults"]} 条。'
                f'本轮产物 `notes/{ARTIFACT}`，SHA-256={checkpoint["artifactSha256"]}。'
                '这些不是交付或满意度。先运行 `multi-freehand plugin growth consume`，把观测与摘要交给工具比对。'
                '核验通过后用这份证据检查一件实际变化，再汇报；不以复述前缀代替核验。')
    if channel_review(start):
        fact = evidence_text(channel_evidence(ctx.home))
        return ('## 成长链路：渠道证据复核' + fact) if fact else ''
    watch = state.get('adoptionWatch')
    arrival = adoption_arrival_note(ctx, start, watch)
    if arrival:
        return arrival
    transfer_item = state.get('adoptionTransfer')
    if isinstance(transfer_item,dict) and transfer_item.get('status')=='ready' and ctx.agent_kind=='chat':
        item = transfer.ready(state,start,inputs(start),adoption.shared_revision(ctx),c.now_ms(),
                              f'agent:{PILOT}',is_router(start),adoption.configured_practice(ctx.config))
        if item:
            found = feedback_candidate(ctx,state,item['watchId'])
            if found['status']=='review_ready':
                return feedback_note(found) if is_router(start) else ''
            return transfer.cue(item)
    if adoption_work(start) and watch:
        try:
            wanted = requested_adoption(start, watch)
        except ValueError:
            return ''
        view = adoption.read_status(ctx, watch, adoption_rows(ctx), wanted)
        # The actual next action replaces a static reminder to recheck the same artifact.
        if view['status']=='closed' and view['watchId'] in state.get('adoptionReviews', {}):
            record = state['adoptionReviews'][view['watchId']]
            verdict = {'unknown':'用户反馈未知', 'positive':'有明确正向反馈，仅适用于这次回复',
                       'negative':'有明确负向反馈；复盘实际改动后再决定是否收窄',
                       'mixed':'有正反两种明确反馈；先分清各自针对的问题'}[record['feedback']]
            found = feedback_candidate(ctx, state, view['watchId'])
            if found['status']=='review_ready':
                return feedback_note(found)
            return ('## 成长链路：真实应用核验\n已留存一次具体改动与原会话写入证据；'+verdict+'。'
                    '需要复盘时查 `growth adoption_report`，不将单次反馈直接扩展到别的渠道。')
        return adoption_note(view)
    if is_router(start) and records:
        latest = records[-1]
        task = ('上一轮是纯文本收尾；先用工具完成或核验一件会改变下一步的事。'
                if latest['outcome'] == 'text_only' else
                '上一轮有工具记录也不等于完成；先验一项可定位的产物，再决定下一步。')
        if isinstance(checkpoint, dict) and checkpoint.get('status') == 'verified':
            task += (' 已有跨轮核验通过；若当前仍在推进成长链，取一个真实渠道事件，'
                     '分别核实实际动作、送达证据和明确反馈，再选择要改变的下一步。')
        return ('## 成长链路：上一次 Router 工作轮\n'
                f'运行记录：第 {latest["turn"]} 轮，{latest["outcome"]}，'
                f'工具结果 {latest["toolResults"]} 条。不是交付或用户反馈。'
                + task + evidence_text(channel_evidence(ctx.home)))
    return ''


def endings_baseline(ctx):
    blob = _small_file(ctx.home,ctx.home/'agents'/PILOT/'notes'/work.BASELINE)
    return work.baseline(blob),work.signature(blob)


def work_ready(ctx, state, start):
    item = state.get('endingsWork')
    trigger = work.trigger_key(item,start,inputs(start),f'agent:{PILOT}',is_router(start))
    if not trigger:
        return None
    _, digest = endings_baseline(ctx)
    if digest != item['baselineSha256']:
        return None
    # Require the source Router work to have really closed; do not bind by
    # Worker counter alone (that counter can repeat across restarts).
    rows = tail_rows(ctx.home/'states'/PILOT/'events.jsonl',f'agent:{PILOT}',
                     kinds={'turn_start','turn_end'})
    anchor = [i for i,r in enumerate(rows) if r.get('kind')=='turn_start' and r.get('ts')==item['sourceAt']
              and r.get('turn')==item['sourceTurn'] and delivery_key(r)==item['sourceKey'] and is_router(r)]
    if len(anchor)!=1 or len(rows)<=anchor[0]+1:
        return None
    end = rows[anchor[0]+1]
    if (end.get('kind')!='turn_end' or end.get('turn')!=item['sourceTurn'] or end.get('status')!='replied'
            or type(end.get('ts')) not in (int,float) or not item['sourceAt']<end['ts']<start['ts']):
        return None
    return item, trigger


def endings_work(op, args, state, ctx):
    if ctx.agent_id!=PILOT or ctx.agent_kind!='chat':
        raise ValueError('Endings comparison is scoped to the local work pilot')
    _, start = live(ctx)
    item = state.get('endingsWork')
    if op=='arm_endings_comparison':
        if args or not is_router(start):
            raise ValueError('Arm comparison requires a local Router-only work turn and no arguments')
        before, digest = endings_baseline(ctx)
        if before is None or type(start.get('ts')) not in (int,float) or not work.cutoff(before)<start['ts']:
            raise ValueError('An earlier checked baseline is required')
        if item and item.get('status')=='completed' and item.get('baselineSha256')==digest:
            return {'status':'baseline_already_compared','workId':item['workId']}
        if item and item.get('status')=='ready' and item.get('baselineSha256')==digest and item['expiresMs']>c.now_ms():
            return {k:v for k,v in item.items() if k!='snapshot'}
        snapshot = channel_endings(ctx,start)
        if not work.compare(before,snapshot):
            return {'status':'no_changed_runtime_evidence_at_cutoff'}
        item = {'workId':c.uid('work'), 'status':'ready','sourceAt':start['ts'], 'sourceTurn':start['turn'],
                'sourceKey':delivery_key(start), 'baselineSha256':digest,
                'expiresMs':c.now_ms()+work.TTL_MS,'snapshot':snapshot}
        state['endingsWork'] = item
        return {k:v for k,v in item.items() if k!='snapshot'}
    if set(args)!={'workId'} or not item or args['workId']!=item.get('workId'):
        raise ValueError('Pass exactly the workId from the actual work prefix')
    if (item['status']=='completed' and item['result']['verifiedIn']['deliveryKey']==delivery_key(start)
            and item['result']['verifiedIn']['startedAt']==(start or {}).get('ts')):
        return item['result']
    ready = work_ready(ctx,state,start)
    if ready is None:
        raise ValueError('No matching ready comparison in this work turn')
    _, trigger = ready
    loc = work.prefix_proof(ctx.home/'states'/PILOT,start,inputs(start),item)
    if not loc:
        raise ValueError('Cannot verify the pending work in this turn first model request')
    before,digest = endings_baseline(ctx)
    if digest!=item['baselineSha256']:
        raise ValueError('Checked baseline has changed')
    changes = work.compare(before,item['snapshot'])
    result = {'workId':item['workId'],'status':'completed','baselineSha256':digest,
              'baselineAt':before['cutoffAt'],'cutoffAt':item['sourceAt'],'changes':changes,
              'verifiedIn':{**loc,'workerTurn':start['turn'], 'deliveryKey':delivery_key(start), 'startedAt':start['ts']}}
    result['verifiedIn']['workTriggerDeliveryKey'] = trigger
    item.pop('snapshot')
    item.update(status='completed',result=result)
    return result


def own_channel_binding(ctx):
    base = ctx.home/'states'/ctx.agent_id
    record = base/'record.json'
    if record.resolve()!=record or not record.is_file() or record.stat().st_size>16*1024:
        raise ValueError('Own channel binding unavailable')
    current_record = c.read_json(record,{})
    if not isinstance(current_record,dict):
        raise ValueError('Own channel binding unavailable')
    channel,account = current_record.get('channel'),current_record.get('account')
    if (current_record.get('id')!=ctx.agent_id or current_record.get('kind')!='chat'
            or not isinstance(channel,str) or not isinstance(account,str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,150}',account)):
        raise ValueError('Own channel binding unavailable')
    return base,channel,account


def channel_reply_projection(ctx):
    if ctx.agent_kind!='chat' or not ADDRESS_ID.fullmatch(ctx.agent_id):
        return ''
    try:
        base,channel,account = own_channel_binding(ctx)
        if channel not in channel_reply.SCOPES:
            return ''
        marker = base/'running'
        if marker.resolve()!=marker:
            return ''
        life = tail_rows(base/'events.jsonl',f'agent:{ctx.agent_id}',limit=LOCAL_ADOPTION_LIMIT,
                         kinds={'turn_start','turn_end'})
        start = current(life,c.read_json(marker,None))
        if not start or type(start.get('ts')) not in (int,float):
            return ''
        review = channel_reply.review_selector(start,f'agent:{ctx.agent_id}')
        if not review and not channel_reply.one(start,channel,account):
            return ''
        if not channel_reply.review_supported(adoption.shared_revision(ctx),adoption.configured_practice(ctx.config)):
            return ''
        if review:
            key = review['message']['deliveryKey']
            options = '；'.join(f'{name}={meaning}' for name,meaning in channel_reply.CHANGE.items())
            return ('## 成长链路：复核刚才的本渠道回复\n'
                    f'先用 `growth audit_channel_reply` 把 {json.dumps({"deliveryKey":key})} 交回核验。'
                    '仅结果为 needs_review_of_actual_change，再在本线对照原意与实际发送，确认有哪一处因实践而改变。'
                    '匹配时用 `growth record_channel_reply_change` 交回 deliveryKey、revision、jobId 和 change 枚举；'
                    f'{options} 证据不足就保持未知。只记可核的表达或判断变化，不发消息，也不填写送达或反馈。')
        return channel_reply.arrival_cue(base,start,life,channel,account)
    except (OSError,ValueError,TypeError,AttributeError,RuntimeError,RecursionError):
        return ''


def own_review_rows(ctx):
    base,channel,account = own_channel_binding(ctx)
    marker = base/'running'
    if marker.resolve()!=marker:
        raise ValueError('Own work turn unavailable')
    lifecycle = tail_rows(base/'events.jsonl',f'agent:{ctx.agent_id}',limit=LOCAL_ADOPTION_LIMIT,
                          kinds={'turn_start','turn_end'})
    return base,channel,account,lifecycle,current(lifecycle,c.read_json(marker,None))


def channel_reply_change(op,ctx,args,state):
    if ctx.agent_kind!='chat' or not ADDRESS_ID.fullmatch(ctx.agent_id):
        raise ValueError('Requires a supported direct channel Chat')
    _,channel,account,_,start = own_review_rows(ctx)
    if channel not in channel_reply.SCOPES:
        raise ValueError('Requires a supported direct channel')
    if op == 'record_channel_reply_change':
        channel_reply.record_args(args)
    elif (set(args)!={'deliveryKey'} or not isinstance(args['deliveryKey'],str)
          or not adoption.KEY.fullmatch(args['deliveryKey'])):
        raise ValueError('Specify exact deliveryKey')
    review = channel_reply.review_selector(start,f'agent:{ctx.agent_id}')
    if not (review and review['message']['deliveryKey']==args['deliveryKey'] or
            op=='channel_reply_change_report' and is_router(start)):
        raise ValueError('Change review requires the named same-channel internal work turn')
    catalog = state.get('channelReplyChanges',{})
    binding = f'{ctx.agent_id}:{channel}:{account}'
    history = catalog.get(binding,{})
    prior = history.get(args['deliveryKey'])
    if op=='channel_reply_change_report':
        return prior or {'status':'no_record','deliveryKey':args['deliveryKey']}
    if prior is not None:
        if prior.get('reviewDeliveryKey')!=review['id'] or any(prior.get(k)!=v for k,v in args.items()):
            raise ValueError('This inbound already has a different change review')
        return prior
    proof = audit_channel_reply(ctx,{'deliveryKey':args['deliveryKey']})
    record = channel_reply.record_review(review,args,proof,time.time())
    history[args['deliveryKey']] = record
    recent = sorted(history, key=lambda k:history[k]['recordedAt'], reverse=True)[:channel_reply.REVIEW_LIMIT]
    catalog[binding] = {key:history[key] for key in recent}
    state['channelReplyChanges'] = catalog
    return record


def audit_channel_reply(ctx, args):
    if (ctx.agent_kind!='chat' or not ADDRESS_ID.fullmatch(ctx.agent_id)
            or set(args)-{'deliveryKey'} or ('deliveryKey' in args and (
                not isinstance(args['deliveryKey'],str) or not adoption.KEY.fullmatch(args['deliveryKey'])))):
        raise ValueError('Use this Chat and an optional exact deliveryKey')
    _,start = own_turns(ctx)
    rows = inputs(start)
    if not (is_router(start) or len(rows)==1 and delivery_key(start)
            and rows[0].get('source') == f'agent:{ctx.agent_id}'
            and rows[0].get('description')==channel_reply.REVIEW):
        raise ValueError('Channel reply audit requires an own-channel internal work turn')
    if not is_router(start) and (not isinstance(rows[0].get('message'),dict)
            or args!={'deliveryKey':rows[0]['message'].get('deliveryKey')}
            or 'deliveryKey' not in args):
        raise ValueError('Use the exact deliveryKey named by this internal review')
    base,channel,account,lifecycle,source_start = own_review_rows(ctx)
    if channel=='local':
        return {'reason':'use_local_adoption_audit'}
    if (source_start is None or source_start.get('ts')!=start.get('ts') or inputs(source_start)!=rows):
        raise ValueError('Own work turn unavailable')
    review = channel_reply.review_selector(source_start,f'agent:{ctx.agent_id}')
    if review is not None:
        review = {**review,'_workStart':start['ts']}
    selected = adoption.shared_revision(ctx)
    return channel_reply.audit(base,lifecycle,channel,account,args.get('deliveryKey'),selected,review=review,
                               configured=adoption.configured_practice(ctx.config))


def own_channel_feedback(ctx, state):
    if ctx.agent_kind!='chat' or not ADDRESS_ID.fullmatch(ctx.agent_id):
        raise ValueError('Feedback review requires an own-channel Router work turn')
    base,channel,account,life,start = own_review_rows(ctx)
    if channel != 'lark' or not is_router(start):
        raise ValueError('Feedback review requires a Feishu Router work turn')
    catalog = state.get('channelReplyChanges',{}).get(f'{ctx.agent_id}:{channel}:{account}',{})
    return catalog, (lambda: channel_feedback.discover(ctx.home,base,life,account,catalog,start['ts']))


def channel_feedback_work(op, ctx, args, state):
    catalog, find = own_channel_feedback(ctx, state)
    if op == 'channel_feedback_candidate':
        if args:
            raise ValueError('Channel feedback candidate takes no selectors')
        result = find()
        return {'status':'review_ready',**result} if result else {'status':'no_reference_verified_in_retained_window'}
    if (set(args)!={'deliveryKey','feedbackDeliveryKey','outcome'} or any(not isinstance(v,str) for v in args.values())
            or not all(adoption.KEY.fullmatch(args[k]) for k in ('deliveryKey','feedbackDeliveryKey'))
            or args['outcome'] not in ('positive','negative','skip')):
        raise ValueError('Provide exact deliveryKey, feedbackDeliveryKey, and positive, negative or skip')
    key, loc, outcome = (args[k] for k in ('deliveryKey','feedbackDeliveryKey','outcome'))
    for source, record in catalog.items():
        prior = next((item for item in record.get('feedbackSources',[]) if item['deliveryKey']==loc),None)
        if prior or loc in record.get('feedbackSkipped',[]):
            if source != key or (prior['outcome'] if prior else 'skip') != outcome:
                raise ValueError('This feedback delivery already has a different review')
            return {**args,'status':'reviewed' if prior else 'skipped','feedback':record.get('feedback','unknown')}
    candidate = find()
    if not candidate or candidate['deliveryKey'] != key or candidate['feedbackDeliveryKey'] != loc:
        raise ValueError('Feedback requires the currently identified same-channel native reference')
    record = catalog[key]
    if outcome == 'skip':
        record.setdefault('feedbackSkipped',[]).append(loc)
        return {**args,'status':'skipped','feedback':record.get('feedback','unknown')}
    signals = record.setdefault('feedbackSources',[])
    signals.append({**{k:v for k,v in candidate.items() if k not in ('deliveryKey','feedbackDeliveryKey')},
                    'deliveryKey':loc,'outcome':outcome})
    record['feedback'] = feedback.classification(signals)
    return {**args,'status':'reviewed','feedback':record['feedback']}


def channel_feedback_note(ctx):
    try:
        # Do not open the state file in ordinary user, mixed or other channel turns.
        own_channel_feedback(ctx, {})
        with c.state_lock(PDIR):
            state = c.load_state(PDIR, SEED)
        candidate = channel_feedback_work('channel_feedback_candidate',ctx,{},state)
        if candidate['status'] == 'review_ready':
            identifiers = {k:candidate[k] for k in ('deliveryKey','feedbackDeliveryKey','archiveAt')}
            return ('## 成长链路：待复核的一条飞书原生引用\n'
                    f'{json.dumps(identifiers)}。按本线归档时间和投递核对原话，不把引用自动当评语。'
                    '只在确是明确评价时用 `growth review_channel_feedback` 交回两个投递编号及 positive/negative；'
                    '只是引用追问时用 skip。记录不修改共享实践或人设。')
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,RecursionError):
        pass
    return ''

def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    if op in ('channel_feedback_candidate','review_channel_feedback'):
        return channel_feedback_work(op,ctx,args,state)
    if op in ('record_channel_reply_change','channel_reply_change_report'):
        return channel_reply_change(op,ctx,args,state)
    if op=='audit_channel_reply':
        return audit_channel_reply(ctx,args)
    if op in ('arm_adoption_transfer','verify_adoption_transfer'):
        return transfer_work(op,ctx,args,state)
    if op in ('arm_endings_comparison','finish_endings_comparison'):
        return endings_work(op,args,state,ctx)
    if op in ('audit_channel_endings','audit_channel_tool_offers'):
        if ctx.agent_id!=PILOT or ctx.agent_kind!='chat':
            raise ValueError('Audit is scoped to the local Router-only work turn')
        include_offers = op=='audit_channel_tool_offers'
        older_frames = include_offers and set(args)=={'olderFrames'} and args['olderFrames'] is True
        if args and not older_frames:
            raise ValueError('Audit takes no arguments except olderFrames:true for tool offers')
        _, start = own_turns(ctx)
        if not is_router(start):
            raise ValueError('Audit is scoped to the local Router-only work turn')
        return channel_endings(ctx,start,include_offers=include_offers,older_frames=older_frames)
    if op == 'verify_shared_read':
        if args:
            raise ValueError('No arguments: verify only the current work turn in this Chat')
        _, start = own_turns(ctx)
        rows = inputs(start)
        if not (is_router(start) or len(rows)==1 and rows[0].get('source') in {f'agent:{PILOT}',f'agent:{ctx.agent_id}'}
                and rows[0].get('description')=='核验共享经验是否读入' and delivery_key(start)):
            raise ValueError('Shared practice read verification requires an own-channel work turn')
        base = ctx.home/'states'/ctx.agent_id
        try:
            journal = list(ending.tail(base/'session/log/journal.jsonl',ending.LIMIT))
        except (ValueError,OSError,RuntimeError):
            journal = []
        selected = adoption.shared_revision(ctx,complete_section=True)
        return shared_read.proof(journal,base/'trace',start,rows,selected,complete_section=True)
    if op == 'verify_ending':
        return verify_ending(ctx,args)
    if op == 'receipt':
        if ctx.agent_kind != 'chat' or ctx.agent_id != PILOT:
            raise ValueError('Public-case receipt access is scoped to the local pilot Chat')
        if not args:
            return {'evidence': channel_evidence(ctx.home)}
        case, comment = args.get('case'), args.get('commentId')
        if (set(args) != {'case', 'commentId'} or not isinstance(case, str)
                or not re.fullmatch(r'BV[A-Za-z0-9]{10}', case) or not isinstance(comment, str)
                or not re.fullmatch(r'[0-9]{1,32}', comment)):
            raise ValueError('Scoped receipt requires both case (BVID) and commentId (decimal string)')
        return {'evidence': channel_evidence(ctx.home, (case, comment))}
    if op == 'verify_observation':
        result = own_observation(ctx)
        if (result is None or args != result[0] or type(args.get('sourceTurn')) is not int
                or type(args.get('toolResults')) is not int):
            raise ValueError('No matching own-channel observation in the current work turn')
        last, verified_in = result
        return {'verified': True, **last, 'verifiedIn': verified_in}
    records, start = live(ctx)
    if op in ('adoption_feedback_candidate','skip_adoption_feedback_candidate'):
        if ctx.agent_kind != 'chat' or not adoption_work(start):
            raise ValueError('Feedback review requires a local internal work turn')
        skip = op == 'skip_adoption_feedback_candidate'
        wid = args.get('watchId')
        if (set(args) != ({'watchId','feedbackDeliveryKey'} if skip else {'watchId'})
                or not isinstance(wid,str) or not application.WATCH.fullmatch(wid)):
            raise ValueError('Provide watchId and, when skipping, feedbackDeliveryKey')
        if not skip:
            return feedback_candidate(ctx,state,wid)
        loc = args['feedbackDeliveryKey']
        if not isinstance(loc,str) or not adoption.KEY.fullmatch(loc):
            raise ValueError('Provide a valid feedbackDeliveryKey')
        record = state.get('adoptionReviews',{}).get(wid) or {}
        prior = record.get('feedbackSkipped',[])
        if loc in prior:
            return {'status':'skipped','watchId':wid,'deliveryKey':loc}
        found = feedback_candidate(ctx,state,wid)
        if found.get('deliveryKey') != loc:
            raise ValueError('Only the currently verified reference candidate can be skipped')
        record['feedbackSkipped'] = [*prior,loc]
        return {'status':'skipped','watchId':wid,'deliveryKey':loc}
    if op == 'record_adoption_feedback':
        if ctx.agent_kind != 'chat' or not adoption_work(start):
            raise ValueError('Feedback review requires a local internal work turn')
        wid, loc, outcome, quote = feedback.parse(args)
        reviews = state.get('adoptionReviews',{})
        record = reviews.get(wid)
        if not record:
            raise ValueError('A reviewed application is required before recording feedback')
        signals = record.get('feedbackSources',[])
        for other_id, other in reviews.items():
            for item in other.get('feedbackSources',[]):
                if item['deliveryKey']==loc:
                    if other_id==wid and item['outcome']==outcome:
                        return {'watchId':wid,'feedback':record['feedback'],'source':item}
                    raise ValueError('The same feedback delivery already has a different review')
        if len(signals)>=feedback.LIMIT:
            raise ValueError('This reviewed application has reached its feedback record limit')
        link = feedback.proof(ctx.home, adoption_rows(ctx), record, loc, quote)
        signals.append({**link,'outcome':outcome})
        record['feedbackSources'] = signals
        record['feedback'] = feedback.classification(signals)
        return {'watchId':wid,'feedback':record['feedback'],'source':signals[-1]}
    if op in ('audit_adoption', 'record_adoption', 'adoption_report'):
        if ctx.agent_kind != 'chat':
            raise ValueError('Adoption review requires the local Chat')
        reviews = state.get('adoptionReviews', {})
        if op == 'adoption_report':
            watch_id = args.get('watchId')
            if set(args) != {'watchId'} or not isinstance(watch_id, str) or not application.WATCH.fullmatch(watch_id):
                raise ValueError('Provide watchId')
            return reviews.get(watch_id, {'status':'not_recorded','watchId':watch_id})
        if not adoption_work(start):
            raise ValueError('Adoption review requires an internal work turn')
        extra = ('replyId','kind','change') if op == 'record_adoption' else ()
        if extra and 'check' in args:
            extra += ('check',)
        loc = application.identifiers(args, extra)
        watch = state.get('adoptionWatch')
        if op == 'record_adoption':
            proposal = application.proposed(args)
            prior = reviews.get(loc['watchId'])
            if prior:
                if (prior.get('check') == proposal.get('check')
                        and all(prior.get(k)==v for k,v in {**loc,**proposal}.items())):
                    return prior
                raise ValueError('The reviewed application already has a different record')
        wanted = requested_adoption(start, watch)
        view = adoption.read_status(ctx, watch, adoption_rows(ctx), wanted)
        application.ready(loc, view)
        audit = application.check(ctx.home, view)
        if op == 'audit_adoption':
            return audit
        if 'check' in proposal:
            configured = adoption.configured_practice(c.load_config(PDIR))
            match = {'memoryId':view['memoryId'],'revision':loc['revision']}
            if configured != match or adoption.shared_revision(ctx) != match:
                raise ValueError('The current reviewed result-evidence practice must be configured for check')
        record = application.make_record(loc, proposal, view, audit, c.now_ms())
        # Recheck after reading the reply: Memory may have changed independently.
        application.ready(loc, adoption.read_status(ctx, watch, adoption_rows(ctx), wanted))
        reviews[loc['watchId']] = record
        if len(reviews) > application.LIMIT:
            del reviews[min(reviews, key=lambda key: reviews[key]['recordedAt'])]
        state['adoptionReviews'] = reviews
        watch['closed'] = loc['deliveryKey']
        return record
    if op in ('arm_adoption', 'adoption_status', 'review_adoption'):
        if ctx.agent_kind != 'chat':
            raise ValueError('Adoption watch requires the local Chat')
        watch = state.get('adoptionWatch')
        if op == 'adoption_status':
            return adoption.read_status(ctx, watch, adoption_rows(ctx), requested_adoption(start, watch))
        if op == 'arm_adoption':
            if not is_router(start) or start is None or set(args) != {'memoryId'}:
                raise ValueError('Arm adoption requires a local Router-only turn with memoryId')
            shared = adoption.shared_revision(ctx)
            if shared is None or args['memoryId'] != shared['memoryId']:
                raise ValueError('Arm adoption requires the current shared practice')
            if (watch and not watch.get('closed') and watch.get('memoryId')==shared['memoryId']
                    and watch.get('revision')==shared['revision'] and len(watch.get('skipped',[]))<32):
                return {k:v for k,v in watch.items() if k != 'skipped'}
            watch = {**shared, 'watchId': c.uid('watch'), 'sinceMs':c.now_ms()}
            state['adoptionWatch'] = watch
            return watch
        if not adoption_work(start) or set(args) != {'watchId','deliveryKey','action'} or args['action'] not in ('skip','close'):
            raise ValueError('Review requires a work turn, watchId, deliveryKey and action skip/close')
        if isinstance(watch,dict) and args['watchId']==watch['watchId']:
            if (args['action']=='skip' and args['deliveryKey'] in watch.get('skipped',[])
                    or args['action']=='close' and args['deliveryKey']==watch.get('closed')):
                return adoption.read_status(ctx, watch, adoption_rows(ctx))
        view = adoption.read_status(ctx, watch, adoption_rows(ctx), requested_adoption(start, watch))
        if (view['status']!='review_ready' or args['watchId']!=view['watchId']
                or args['deliveryKey']!=view['deliveryKey']):
            raise ValueError('Review requires the currently identified local candidate')
        if args['action']=='skip':
            watch.setdefault('skipped',[]).append(view['deliveryKey'])
        else:
            watch['closed'] = view['deliveryKey']
        return adoption.read_status(ctx, watch, adoption_rows(ctx))
    prior = state.get('checkpoint')
    if op == 'inspect':
        return {'latestRouterTurn': records[-1] if records else None, 'checkpoint': prior}
    if op == 'arm':
        if not is_router(start) or start is None:
            raise ValueError('Arm requires a live Router-only turn')
        if prior and prior.get('sourceKey') == delivery_key(start):
            return prior
        if prior and prior.get('status') == 'waiting':
            raise ValueError('A checkpoint is already waiting')
        digest = artifact_digest(ctx)
        if digest is None:
            raise ValueError('A bounded regression artifact is required before arming')
        checkpoint = {'artifactSha256': digest, 'checkpointId': c.uid('checkpoint'), 'sourceTurn': start['turn'],
                      'sourceKey': delivery_key(start), 'status': 'waiting'}
        state['checkpoint'] = checkpoint
        return checkpoint
    if not isinstance(prior, dict) or args.get('checkpointId') != prior.get('checkpointId'):
        raise ValueError('Checkpoint not found')
    if op == 'cancel':
        if prior['status'] == 'waiting':
            prior['status'] = 'cancelled'
        return prior
    follow_key = followup_key(start, prior)
    if start is None or follow_key in (None, prior['sourceKey']):
        raise ValueError('Consume requires the matching self-check in a different real turn')
    if prior['status'] == 'verified' and prior.get('verifiedKey') == follow_key:
        return prior
    if prior['status'] != 'waiting':
        raise ValueError('Checkpoint is closed')
    evidence = next((row for row in reversed(records) if row['turn'] == prior['sourceTurn'] and row['deliveryKey'] == prior['sourceKey']), None)
    if (evidence is None or args.get('artifactSha256') != prior['artifactSha256']
            or artifact_digest(ctx) != prior['artifactSha256']
            or type(args.get('sourceTurn')) is not int or args['sourceTurn'] != evidence['turn']
            or args.get('outcome') != evidence['outcome']
            or type(args.get('toolResults')) is not int or args['toolResults'] != evidence['toolResults']):
        raise ValueError('Reported observation does not match the completed runtime evidence')
    prior.update(status='verified', verifiedTurn=start['turn'], verifiedKey=follow_key, observation=evidence)
    return prior


def main() -> int:
    argv = sys.argv[1:]
    if argv == ['chat_turn_prefix']:
        ctx = c.Ctx('growth', PDIR)
        ctx, _ = c.read_agent_input(ctx)
        if ctx.agent_id == PILOT:
            with c.state_lock(PDIR):
                state = c.load_state(PDIR, SEED)
            _, start = live(ctx)
            queued = work_ready(ctx,state,start)
            text = projection(state, ctx) or own_projection(ctx)
            if queued:
                item = work_item.from_endings(queued[0])
                if item is not None:
                    text = '\n\n'.join(x for x in (work_item.render(item), text) if x)
        else:
            text = own_projection(ctx)
        verdict = ending_projection(ctx)
        text = '\n\n'.join(x for x in (text,verdict,channel_reply_projection(ctx),channel_feedback_note(ctx)) if x)
        if text:
            print(text)
        return 0
    persist = (lambda _: None) if argv and argv[0] in ('inspect', 'receipt', 'verify_observation', 'adoption_status',
                                                              'audit_adoption', 'adoption_report', 'verify_ending',
                                                              'adoption_feedback_candidate', 'verify_shared_read',
                                                              'audit_channel_endings', 'audit_channel_tool_offers', 'audit_channel_reply', 'channel_reply_change_report', 'channel_feedback_candidate') else None
    help_extra = ('consume takes checkpointId, sourceTurn, outcome, toolResults, artifactSha256 from the next prefix. '
                  'cancel takes checkpointId. A checkpoint verifies one context handoff, not delivery or growth quality.')
    return c.run_domain('growth', PDIR, SEED, OPS, execute, persist=persist, extra_help=help_extra)


if __name__ == '__main__':
    raise SystemExit(main())
