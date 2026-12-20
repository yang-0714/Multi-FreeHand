"""Bind a local review of a concrete change to independently verified reply evidence."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

from adoption import KEY, SHA

RESULT_CHECK = 'verify_result_separately'
WATCH = re.compile(r'watch-[0-9a-f]{32}\Z')
LIMIT = 32


def identifiers(args, extra=()):
    base = ('watchId', 'deliveryKey', 'revision')
    if set(args) != {*base, *extra} or any(not isinstance(args.get(k), str) for k in base):
        raise ValueError('Specify watchId, deliveryKey, revision and the exact operation fields')
    if not (WATCH.fullmatch(args['watchId']) and KEY.fullmatch(args['deliveryKey']) and SHA.fullmatch(args['revision'])):
        raise ValueError('Invalid adoption identifiers')
    return {k: args[k] for k in base}


def ready(loc, view):
    if view.get('status') != 'review_ready' or any(view.get(k) != v for k, v in loc.items()):
        raise ValueError('No matching current adoption candidate or practice revision')


def check(home, view):
    script = Path(__file__).with_name('check_reply.py')
    try:
        proc = subprocess.run([sys.executable, str(script), '--home', str(home),
                               '--delivery', view['deliveryKey'], '--experience', view['memoryId'],
                               '--revision', view['revision']], env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
                              capture_output=True, text=True, timeout=4, check=True)
        result = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'application':'unverified', 'reason':'evidence_unavailable_or_incomplete', 'feedback':'unknown'}
    if (not isinstance(result, dict) or result.get('deliveryKey') != view['deliveryKey']
            or result.get('workerTurn') != view['workerTurn']):
        return {'application':'unverified', 'reason':'evidence_unavailable_or_incomplete', 'feedback':'unknown'}
    return result


def proposed(args):
    reply = args.get('replyId')
    kind = args.get('kind')
    change = args.get('change')
    if not isinstance(reply, str) or not KEY.fullmatch(reply) or kind not in ('reply_wording', 'reply_decision'):
        raise ValueError('Provide the verified replyId and kind reply_wording or reply_decision')
    if (not isinstance(change, str) or not change.strip() or len(change.strip()) > 240
            or any(unicodedata.category(ch) in ('Cc', 'Cf', 'Zl', 'Zp') for ch in change)):
        raise ValueError('Describe one concrete change in a single line of at most 240 characters')
    proposal = {'replyId':reply, 'kind':kind, 'change':change.strip()}
    if 'check' in args:
        if kind != 'reply_decision' or args['check'] != RESULT_CHECK:
            raise ValueError('The optional check must be verify_result_separately on a reviewed reply_decision')
        proposal['check'] = RESULT_CHECK
    return proposal


def make_record(loc, proposal, view, audit, at):
    outputs = [item for item in audit.get('outputs', []) if item.get('replyId') == proposal['replyId']
               and item.get('checkInReplyRequest') is True and type(item.get('request')) is int
               and SHA.fullmatch(str(item.get('requestSha256', '')))]
    if (audit.get('input') != 'archived_local_user' or audit.get('context') != 'verified_in_first_request'
            or audit.get('reply') != 'persisted_in_original_conversation'
            or audit.get('application') != 'needs_review_of_actual_change'
            or len(outputs) != 1 or type(audit.get('firstRequest')) is not int
            or not SHA.fullmatch(str(audit.get('firstRequestSha256', '')))):
        raise ValueError('Reply evidence is incomplete or does not match the recorded change')
    return {**loc, **proposal, 'status':'reviewed_application', 'memoryId':view['memoryId'],
            'workerTurn':view['workerTurn'], 'firstRequest':audit['firstRequest'],
            'firstRequestSha256':audit['firstRequestSha256'], 'replyRequest':outputs[0]['request'],
            'replyRequestSha256':outputs[0]['requestSha256'], 'recordedAt':at,
            'evidence':'persisted_in_original_conversation', 'feedback':'unknown'}
