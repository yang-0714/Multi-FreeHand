"""One local, short-lived follow-through from a reviewed application."""
from __future__ import annotations

import math
import re

import application
import adoption

DESCRIPTION = '核对已复核应用带入下一轮'
HEADING = '## 成长链路：把真实应用带到下一步'
CHECK = application.RESULT_CHECK
TTL_MS = 30*60*1000


def selectable(state, watch_id, selected, at, configured):
    watch = state.get('adoptionWatch') or {}
    record = state.get('adoptionReviews', {}).get(watch_id) or {}
    recorded = record.get('recordedAt')
    ref = record.get('deliveryKey')
    if (not isinstance(watch_id,str) or not application.WATCH.fullmatch(watch_id)
            or watch_id != record.get('watchId') or watch_id != watch.get('watchId')
            or not isinstance(ref,str) or not adoption.KEY.fullmatch(ref) or watch.get('closed')!=ref
            or record.get('status')!='reviewed_application' or record.get('kind')!='reply_decision'
            or record.get('evidence')!='persisted_in_original_conversation'
            or record.get('feedback') not in ('unknown','positive')
            or type(recorded) is not int or not 0 <= at-recorded < adoption.ARCHIVE_RETENTION_MS
            or record.get('check')!=CHECK or selected is None or selected!=configured
            or not adoption.SHA.fullmatch(str(record.get('revision','')))
            or selected != {k:record[k] for k in ('memoryId','revision')}
            or any(watch.get(k)!=record[k] for k in ('memoryId','revision'))):
        return None
    return record


def ready(state, start, rows, selected, now, pilot, router, configured):
    item = state.get('adoptionTransfer')
    if not isinstance(item,dict) or item.get('status')!='ready' or item.get('check')!=CHECK:
        return None
    stamp = start.get('ts') if isinstance(start,dict) else None
    armed, expires = item.get('armedAt'),item.get('expiresMs')
    if (type(stamp) not in (float,int) or not math.isfinite(stamp)
            or type(armed) is not int or expires!=armed+TTL_MS
            or not armed < stamp*1000 <= now < expires
            or not rows or any(r.get('id')==item.get('sourceKey') for r in rows)):
        return None
    record = selectable(state,item.get('watchId'),selected,now,configured)
    if not record or any(item.get(k)!=record[k] for k in ('recordedAt','revision')):
        return None
    if router:
        return item
    matches = [r for r in rows if r.get('source')==pilot]
    if (len(matches)!=1 or matches[0].get('description')!=DESCRIPTION
            or matches[0].get('message')!={'watchId':item['watchId']}
            or any(r is not matches[0] and not re.fullmatch(r'agent:task-[0-9]+',str(r.get('source','')))
                   for r in rows)):
        return None
    return item


def cue(item):
    args = '{"watchId":"'+item['watchId']+'"}'
    return (HEADING+'\n'
            '已有一次复核：确认结果之前，做了独立只读查证，而不是用成功回执下结论。'
            '下一件同类工作先找一项能独立验证结果的证据；找不到就只报告已证实的回执。'
            '这不代表用户认可或新增应用。'
            f'先调用 `growth verify_adoption_transfer {args}` 核对这一步确实进入本轮首请求。')
