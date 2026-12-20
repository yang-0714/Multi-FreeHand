import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from multi_freehand.runtime import config as cfg, prompts
from multi_freehand.runtime.calltrace import Trace
from multi_freehand.runtime.local_channel import deliver


PROJECT = Path(__file__).resolve().parents[1]
LOCAL = 'chat-local-default'
SELF = 'agent:' + LOCAL


class GrowthLoopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.plugin = self.home / 'plugins/internal/growth'
        for source, target in [(PROJECT/'plugins/_shared', self.home/'plugins/_shared'),
                               (PROJECT/'plugins/internal/growth', self.plugin)]:
            shutil.copytree(source, target, ignore=shutil.ignore_patterns('state', '__pycache__'))
        self.record = {'id': LOCAL, 'kind': 'chat', 'channel': 'local', 'account': 'default'}
        cfg.write_agent_record(self.home, self.record)
        self.event_file = cfg.events_path(self.home, LOCAL)
        self.artifact = self.home / 'agents' / LOCAL / 'notes' / 'growth-loop-regression.json'
        self.artifact.parent.mkdir(parents=True)
        self.artifact.write_text('fixture regression artifact')

    def tool(self, op, args=None, error=None, agent=SELF):
        result = subprocess.run([sys.executable, str(self.plugin/'cli.py'), op, json.dumps(args or {})],
                                env={**os.environ, 'MULTI_FREEHAND_HOME': str(self.home), 'MULTI_FREEHAND_AGENT': agent},
                                capture_output=True, text=True, timeout=4)
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def event(self, kind, *, agent=SELF, **fields):
        cfg.append_jsonl(self.event_file, {'kind': kind, 'agent': agent, **fields})

    def start(self, n, delivery, source='plugin:router', description='wake', message=None, extra=None):
        self.event('turn_start', turn=n, inputs=[{'source': source, 'id': delivery, 'description': description,
                                                 'message': message or {}}] + (extra or []))
        cfg.running_path(self.home, LOCAL).write_text(json.dumps({'turn': n}))

    def end(self, n, summary='untrusted summary marker'):
        self.event('turn_end', turn=n, status='replied', summary=summary)

    def source(self):
        self.start(7, 'wake-old')
        self.end(7)
        self.start(8, 'wake-new')

    def follow(self, checkpoint, *, same_number=False, extra=None):
        self.start(8 if same_number else 9, 'self-check', source=SELF, description='核验成长链路下一次调用',
                   message={'checkpointId': checkpoint['checkpointId'], 'text': 'untrusted body marker'}, extra=extra)

    def test_read_projection_and_exact_handoff_through_real_prefix(self):
        self.source()
        prefix = prompts.turn_prefix(self.home, self.record)
        self.assertIn('第 7 轮，text_only', prefix)
        self.assertNotIn('untrusted summary marker', prefix)
        self.assertEqual(self.tool('inspect')['latestRouterTurn']['outcome'], 'text_only')
        kp = self.tool('arm')
        self.assertEqual(kp, self.tool('arm'))
        self.tool('consume', kp, error='different real turn')
        self.event('tool_end', tool='bash', result='untrusted tool marker')
        self.event('tool_end', tool='bash', agent='agent:chat-not-mine', result='other agent')
        self.end(8)
        self.follow(kp, same_number=True, extra=[{'source':'agent:task-42','id':'task-delivery'}])
        stored = cfg.read_jsonl(self.event_file)
        stored[-1]['inputs'].reverse()
        self.event_file.write_text(''.join(json.dumps(row)+'\n' for row in stored))
        prefix = prompts.turn_prefix(self.home, self.record)
        self.assertIn(kp['checkpointId'], prefix)
        self.assertIn('第 8 轮，终止分类 tools_recorded，工具结果 1 条', prefix)
        self.assertNotIn('untrusted tool marker', prefix)
        self.assertNotIn('untrusted body marker', prefix)
        self.assertNotIn('跨轮核验', prompts.turn_prefix(self.home, {**self.record, 'id': 'chat-other'}))
        args = {'checkpointId': kp['checkpointId'], 'sourceTurn': 8, 'outcome': 'tools_recorded',
                'toolResults': 1, 'artifactSha256': kp['artifactSha256']}
        self.tool('consume', {**args, 'toolResults': 2}, error='does not match')
        self.assertEqual(self.tool('inspect')['checkpoint']['status'], 'waiting')
        self.artifact.write_text('fixture changed')
        self.assertNotIn('跨轮核验', prompts.turn_prefix(self.home, self.record))
        self.tool('consume', args, error='does not match')
        self.artifact.write_text('fixture regression artifact')
        result = self.tool('consume', args)
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['verifiedKey'], 'self-check')
        self.assertEqual(result, self.tool('consume', args))
        self.assertNotIn('跨轮核验', prompts.turn_prefix(self.home, self.record))

    def test_mixed_user_turn_never_gets_pilot_context_or_consumes(self):
        self.source()
        kp = self.tool('arm')
        self.end(8)
        extra = [{'source': 'channel:local:default:viewer', 'id':'real-user', 'message': {'text':'untrusted user'}}]
        self.follow(kp, extra=extra)
        self.assertNotIn('成长链路', prompts.turn_prefix(self.home, self.record))
        self.tool('consume', kp, error='different real turn')
        self.assertEqual(self.tool('cancel', kp)['status'], 'cancelled')
        self.tool('inspect', error='scoped', agent='agent:chat-other')

    def test_tail_with_no_start_does_not_project_unverified_turn(self):
        self.source()
        self.event('tool_end', tool='bash', result='A' * (257 * 1024))
        self.end(8)
        self.start(9, 'fresh')
        with self.event_file.open('ab') as stream:
            stream.write(b'{"agent":"agent:chat-local-default","kind":"turn_end"')
        self.assertIsNone(self.tool('inspect')['latestRouterTurn'])
        self.assertNotIn('成长链路', prompts.turn_prefix(self.home, self.record))

    def channel_fixture(self):
        video = 'BV0000000000'
        base = self.home/'states/chat-bili-123'
        receipt = base/'bili-exploration-receipts'/(video+'.json')
        output = base/'session/log/outputs/t2235_c2.txt'
        receipt.parent.mkdir(parents=True)
        output.parent.mkdir(parents=True)
        self.artifact.with_name('growth-public-case.json').write_text(json.dumps(
            {'agent':'chat-bili-123', 'video':video, 'review':output.name}))
        fixture = {'operation':'send', 'target':f'comment:{video}', 'sent':True, 'unknownOutcome':False, 'messageId':'555',
                   'text':'RAW_COMMENT_MUST_NOT_APPEAR', 'feedback':'positive'}
        receipt.write_text(json.dumps(fixture))
        criteria = '{ok,listed:any(.data.comments[]?; (.id|tostring)=="555")}'
        command = f"$ set -o pipefail; bili video {video} --comments --json | jq -c '{criteria}'"
        return video, receipt, output, fixture, command

    def test_channel_evidence_does_not_claim_visibility_or_feedback_from_receipt(self):
        _, receipt, output, fixture, command = self.channel_fixture()
        output.write_text(command.replace('555','444')+'\n{"ok":true,"listed":false}\n')
        self.assertEqual(self.tool('receipt')['evidence']['visibility'], 'unknown')
        output.write_text(command+'\n{"ok":true,"listed":false}\n')
        self.source()
        self.assertEqual(self.tool('receipt')['evidence']['feedback'], 'not_verified')
        self.start(10,'review',source=SELF,description='核验公开渠道运行证据')
        prefix = prompts.turn_prefix(self.home, self.record)
        self.assertIn('复查的列表中未见', prefix)
        self.assertIn('未核实明确反馈', prefix)
        self.assertNotIn('RAW_COMMENT_MUST_NOT_APPEAR', prefix)
        self.start(11,'real-user',source='channel:local:default:viewer')
        self.assertNotIn('公开渠道证据', prompts.turn_prefix(self.home, self.record))
        receipt.write_text(json.dumps({**fixture, 'unknownOutcome':True}))
        self.assertIsNone(self.tool('receipt')['evidence'])

    def test_reply_receipt_requires_both_matching_identifiers_and_same_original_target(self):
        video, receipt, output, fixture, command = self.channel_fixture()
        output.write_text(command+'\n{"ok":true,"listed":false}\n')
        self.start(11, 'real-user', source='channel:local:default:viewer')
        match = {'case':video, 'commentId':'555'}
        self.assertEqual(self.tool('receipt', match)['evidence']['visibility'], 'not_seen_at_check')
        self.assertIsNone(self.tool('receipt', {**match, 'commentId':'556'})['evidence'])
        self.assertIsNone(self.tool('receipt', {**match, 'case':'BV1234567890'})['evidence'])
        self.tool('receipt', match, agent='agent:chat-other', error='local pilot Chat')
        self.tool('receipt', {'case':video}, error='both case')
        self.tool('receipt', {**match, 'commentId':555}, error='both case')
        self.tool('receipt', {**match, 'typo':True}, error='both case')
        receipt.write_text(json.dumps({**fixture, 'target':'comment:BV1234567890'}))
        self.assertIsNone(self.tool('receipt', match)['evidence'])
        self.assertIsNone(self.tool('receipt')['evidence'])

    def test_other_lines_project_only_their_owned_observation_in_work_turns(self):
        other = {"id":"chat-github-test", "kind":"chat", "channel":"github", "account":"test"}
        cfg.write_agent_record(self.home, other)
        directory = cfg.events_path(self.home, other['id'])
        agent = 'agent:' + other['id']
        marker = cfg.running_path(self.home, other['id'])
        def emit(kind, **fields):
            cfg.append_jsonl(directory, {'kind':kind, 'agent':agent, **fields})
        def start(n, source, description='', extra=()):
            emit('turn_start', turn=n, inputs=[{'id':'delivery-'+str(n), 'source':source,
                                                  'description':description, 'message':{'text':'DO_NOT_INCLUDE_ME'}}, *extra])
            marker.write_text(json.dumps({'turn':n}))
        self.source()
        self.event('tool_end', tool='bash', result='OTHER_LINE_TOOL')
        self.end(8)
        start(1, 'plugin:router')
        emit('turn_end', turn=1, status='replied', summary='DO_NOT_INCLUDE_SUMMARY')
        start(2, 'plugin:router')
        prefix = prompts.turn_prefix(self.home, other)
        self.assertIn('sourceTurn=1，outcome=text_only，toolResults=0', prefix)
        self.assertIn('先做一件', prefix)
        self.assertNotIn('DO_NOT_INCLUDE', prefix)
        emit('tool_end', result='DO_NOT_INCLUDE_TOOL')
        emit('turn_end', turn=2, status='replied', summary='DO_NOT_INCLUDE_SUMMARY')
        start(3, SELF, '核验本渠道运行证据')
        prefix = prompts.turn_prefix(self.home, other)
        self.assertIn('sourceTurn=2，outcome=tools_recorded，toolResults=1', prefix)
        for marker_text in ('先验一项', 'tools_recorded'):
            self.assertIn(marker_text, prefix)
        for hidden in ('DO_NOT_INCLUDE', 'OTHER_LINE_TOOL', 'sourceTurn=8', '公开渠道证据'):
            self.assertNotIn(hidden, prefix)
        args = {'sourceTurn':2, 'outcome':'tools_recorded', 'toolResults':1}
        self.assertEqual(self.tool('verify_observation', args, agent=agent),
                         {'verified':True, **args, 'verifiedIn':{'workerTurn':3, 'deliveryKey':'delivery-3'}})
        self.tool('verify_observation', {**args, 'toolResults':True}, agent=agent, error='No matching')
        emit('turn_end', turn=3, status='replied', summary='checked')
        start(4, 'channel:github:test:viewer', '核验本渠道运行证据')
        self.assertNotIn('成长链路', prompts.turn_prefix(self.home, other))
        self.tool('verify_observation', args, agent=agent, error='No matching')
        emit('turn_end', turn=4, status='replied', summary='checked')
        start(5, SELF, '核验本渠道运行证据', ({'id':'real-user','source':'channel:github:test:viewer'},))
        self.assertNotIn('成长链路', prompts.turn_prefix(self.home, other))

    def install_shared(self, *, memory_id=None):
        shutil.copytree(PROJECT/'plugins/internal/memory', self.home/'plugins/internal/memory',
                        ignore=shutil.ignore_patterns('state', '__pycache__'))
        self.shared_path = self.home/'plugins/internal/memory/state/state.json'
        now = int(__import__('time').time()*1000)
        self.mid = memory_id or 'memory-' + '5'*32
        self.eid = 'memory-' + '6'*32
        self.shared = {'memories':[{'kind':'event','lineId':None,'learnedAt':now,'memoryId':self.eid},
                       {'kind':'experience','lineId':None,'learnedAt':now,'memoryId':self.mid,'status':'verified',
                        'promoteCriteria':'fixture','reviewedAt':now,'boundary':'BOUNDARY', 'evidence':[self.eid]}],
                       'sharedPractice':{'memoryId':self.mid,'reviewedAt':now,
                                         'practice':{'when':'CONDITION','action':'ACTION','check':'CHECK'}}}
        self.shared_path.parent.mkdir(parents=True)
        self.shared_path.write_text(json.dumps(self.shared))
        self.source()
        rows = cfg.read_jsonl(self.event_file)
        rows[-1]['ts'] = (now-5)/1000
        self.event_file.write_text(''.join(json.dumps(row)+'\n' for row in rows))
        return self.tool('arm_adoption', {'memoryId':self.mid})

    def emit_candidate(self, key, born, seen, n=1, source='channel:local:default:viewer', mixed=False, archives=1, body=None):
        body = body or {'text':'PRIVATE_CANARY '+key,'conversation_id':'CONVERSATION_CANARY'}
        rows = [{'source':source,'id':key,'created_at':born,'message':body}]
        if archives and source.startswith('channel:local:default:'):
            folder = self.event_file.parent/'local'
            folder.mkdir(exist_ok=True)
            for _ in range(archives):
                cfg.append_jsonl(folder/'messages.jsonl', {'scope':'user','account':'default',
                                 'peer':source.split(':',3)[3],'raw':body,'at':int(born*1000)})
        if mixed:
            rows.append({'source':'plugin:router','id':'other'})
        self.event('turn_start', turn=n, ts=seen, inputs=rows)
        self.event('turn_end',turn=n,status='replied',ts=max(seen,time.time()))

    def test_adoption_wait_projects_no_stale_work_until_closed_new_local_input(self):
        watch = self.install_shared(); start = watch['sinceMs']/1000
        params = {'memoryId':self.mid}
        self.assertEqual(watch, self.tool('arm_adoption', params))
        self.assertEqual(self.tool('adoption_status')['status'],'waiting_for_local_user')
        pre = prompts.turn_prefix(self.home, self.record)
        self.assertIn('还在等', pre)
        self.assertNotIn('取一个真实渠道事件', pre)
        self.end(8)
        self.emit_candidate('old-arrival',start-1,start+1)
        self.emit_candidate('forged-body',start+2,start+3,source='agent:'+LOCAL)
        self.emit_candidate('mix',start+4,start+5,mixed=True)
        self.start(9,'wake')
        self.assertEqual(self.tool('adoption_status')['status'],'waiting_for_local_user')
        self.end(9)
        self.emit_candidate('local-first',start+6,start+7)
        self.emit_candidate('local-second',start+8,start+9)  # same Worker turn after restart
        self.start(10,'wake-2')
        self.assertEqual(self.tool('adoption_status')['deliveryKey'],'local-first')
        pre = prompts.turn_prefix(self.home, self.record)
        self.assertIn('投递 local-first', pre)
        self.assertIn(watch['revision'], pre)
        self.assertNotIn('PRIVATE_CANARY',pre)
        self.assertNotIn('CONVERSATION_CANARY',pre)
        args = {'watchId':watch['watchId'],'deliveryKey':'local-first','action':'skip'}
        self.assertEqual(self.tool('review_adoption', args)['deliveryKey'],'local-second')
        self.assertEqual(self.tool('review_adoption', args)['deliveryKey'],'local-second')
        self.tool('review_adoption',{**args,'action':'close'},error='currently identified')
        self.assertEqual(self.tool('review_adoption',{**args,'deliveryKey':'local-second','action':'close'})['status'],'closed')

    def test_old_candidate_must_match_unique_archive_without_blocking_a_later_one(self):
        watch = self.install_shared()
        start = watch['sinceMs']/1000
        self.end(8)
        self.emit_candidate('unarchived-event',start+1,start+2,archives=0)
        self.emit_candidate('ambiguous-event',start+2,start+3,archives=2)
        body = {'text':'same text','conversation_id':'same conversation'}
        self.emit_candidate('same-archive-one',start+4,start+5,body=body)
        self.emit_candidate('same-archive-two',start+5,start+6,body=body,archives=0)
        self.start(9,'wake')
        self.assertEqual(self.tool('adoption_status')['status'],'candidate_archive_unverified')
        self.assertIn('唯一原始入站归档',prompts.turn_prefix(self.home,self.record))
        self.end(9)
        self.emit_candidate('verified-arrival',start+7,start+8)
        self.start(10,'wake-2')
        self.assertEqual(self.tool('adoption_status')['deliveryKey'],'verified-arrival')

    def test_adoption_uses_only_lifecycle_across_noisy_tools_and_keeps_hard_cap(self):
        watch = self.install_shared()
        begin = watch['sinceMs']/1000
        self.end(8)
        self.event('turn_start',turn=9,ts=begin-.002,inputs=[{'source':'plugin:router','id':'baseline'}])
        self.event('turn_end',turn=9,ts=begin-.001,status='replied')
        self.event('tool_end',ts=begin+1,result='PRIVATE_TOOL_OUTPUT'*20000)
        self.start(10,'after-noisy-output')
        state = {p:p.read_bytes() for p in self.plugin.glob('state/*.json')}
        self.assertEqual(self.tool('adoption_status')['status'],'waiting_for_local_user')
        self.assertNotIn('PRIVATE_TOOL_OUTPUT',prompts.turn_prefix(self.home,self.record))
        self.end(10)
        body = {'text':'PRIVATE_NEW_ADOPTION_QUESTION','conversation_id':'CONV_FIXTURE'}
        self.emit_candidate('real-candidate',begin+2,begin+3,body=body)
        self.event('tool_end',ts=begin+4,result='NOISY'*80000)
        self.start(11,'next-work')
        found = self.tool('adoption_status')
        self.assertEqual(found['status'],'review_ready')
        self.assertEqual(found['deliveryKey'],'real-candidate')
        self.assertEqual(found['coverage'],'baseline_in_tail')
        self.assertNotIn('PRIVATE_NEW_ADOPTION_QUESTION',prompts.turn_prefix(self.home,self.record))
        self.end(11)
        self.event('tool_end',ts=begin+5,result='X'*(2*1024*1024+1000))
        self.start(12,'still-bounded')
        self.assertEqual(self.tool('adoption_status')['status'],'history_not_covered')
        self.assertEqual(state,{p:p.read_bytes() for p in state})

    def test_adoption_archive_fallback_separates_arrival_from_worker_evidence(self):
        watch = self.install_shared()
        self.event_file.write_text('')  # simulate loss of the Worker baseline, with a new work turn
        self.start(10, 'next-work')
        archive = self.event_file.parent/'local/messages.jsonl'
        archive.parent.mkdir()
        row = {'scope':'user','account':'default','peer':'viewer',
               'raw':{'text':'FALLBACK_PRIVATE_TEXT','conversation_id':'FALLBACK_PRIVATE_CONV'}}
        cfg.append_jsonl(archive,{**row,'at':watch['sinceMs']-1})
        initial = self.tool('adoption_status')
        self.assertEqual(initial['status'],'waiting_for_local_user')
        self.assertEqual(initial['coverage'],'local_archive_only')
        self.assertEqual(initial['watchId'],watch['watchId'])
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('Worker 日志未覆盖起点',prefix)
        self.assertIn('归档在等待起点之后没有新记录',prefix)
        self.assertNotIn('FALLBACK_PRIVATE_',prefix)
        unchanged = {p:p.read_bytes() for p in self.plugin.glob('state/*.json')}
        cfg.append_jsonl(archive,{**row,'at':watch['sinceMs']})  # millisecond tie is not absence
        second = self.tool('adoption_status')
        self.assertEqual(second['status'],'archived_arrival_without_candidate')
        self.assertEqual(second['coverage'],'local_archive_only')
        self.assertNotIn('deliveryKey',second)
        self.assertIn('Worker 证据不足以核实',prompts.turn_prefix(self.home,self.record))
        self.tool('review_adoption',{'watchId':watch['watchId'],'deliveryKey':'guess','action':'close'},
                  error='currently identified local candidate')
        self.assertEqual(unchanged,{p:p.read_bytes() for p in self.plugin.glob('state/*.json')})

    def test_adoption_archive_fallback_does_not_block_a_later_verified_delivery(self):
        watch = self.install_shared()
        self.event_file.write_text('')
        archive = self.event_file.parent/'local/messages.jsonl'
        archive.parent.mkdir()
        row = {'scope':'user','account':'default','peer':'viewer','raw':{'text':'PRE_ARM'}}
        cfg.append_jsonl(archive,{**row,'at':watch['sinceMs']-1})
        time.sleep(.02)
        born = time.time()
        self.emit_candidate('mixed-work',born,born,n=9,mixed=True)
        self.start(10,'wake-after-mix')
        self.assertEqual(self.tool('adoption_status')['status'],'archived_arrival_without_candidate')
        self.end(10)
        born = time.time()
        self.emit_candidate('one-real-delivery',born,born,n=11)
        self.start(12,'wake-after-single')
        found = self.tool('adoption_status')
        self.assertEqual(found['status'],'review_ready')
        self.assertEqual(found['deliveryKey'],'one-real-delivery')
        self.assertEqual(found['coverage'],'partial_tail')

    def test_adoption_fallback_requires_trustworthy_archive_time_coverage(self):
        watch = self.install_shared()
        self.event_file.write_text('')
        self.start(10,'after-trim')
        archive = self.event_file.parent/'local/messages.jsonl'
        archive.parent.mkdir()
        begin = watch['sinceMs']
        row = {'scope':'user','account':'default','peer':'viewer','raw':{'text':'fixture'}}
        def line(at, **over):
            return json.dumps({**row,'at':at,**over})+'\n'
        for label, raw in (
            ('empty',''),('missing-before',line(begin)),('partial',line(begin-1)+'{"at":'),
            ('damaged',line(begin-1)+'not-json\n'),('wrong-account',line(begin-1,account='other')),
            ('time-reversed',line(begin-1)+line(begin-2)), ('future',line(begin-1)+line(begin+3600000)),
            ('anchor-outside-window',line(begin-1)+line(begin,raw={'text':'x'*(256*1024)})+line(begin)),
        ):
            with self.subTest(label=label):
                archive.write_text(raw)
                self.assertEqual(self.tool('adoption_status')['status'],'history_not_covered')
        archive.unlink()
        self.assertEqual(self.tool('adoption_status')['status'],'history_not_covered')
        state_path = self.plugin/'state/state.json'
        state = json.loads(state_path.read_text())
        old = begin-24*60*60*1000-5000
        state['adoptionWatch']['sinceMs'] = old
        state_path.write_text(json.dumps(state))
        archive.write_text(line(old-1))
        self.assertEqual(self.tool('adoption_status')['status'],'history_not_covered')

    def test_adoption_revision_change_and_coverage_do_not_invent_events(self):
        watch = self.install_shared()
        self.event_file.write_text('')
        self.start(9,'new-with-limited-log')
        self.assertEqual(self.tool('adoption_status')['status'],'history_not_covered')
        self.shared['sharedPractice']['practice']['action'] = 'DIFFERENT'
        self.shared_path.write_text(json.dumps(self.shared))
        self.assertEqual(self.tool('adoption_status')['status'],'practice_changed')
        other = self.tool('arm_adoption', {'memoryId':self.mid})
        self.assertNotEqual(watch['revision'], other['revision'])
        self.shared['memories'] = self.shared['memories'][1:]
        self.shared_path.write_text(json.dumps(self.shared))
        self.assertEqual(self.tool('adoption_status')['status'],'practice_unavailable')

    def candidate_evidence(self, watch, *, revision=None, store=True, before_close=None, reply_text='PRIVATE_REPLY', first_variant='complete', reply_variant=None):
        self.end(8)
        time.sleep(.015)
        born = time.time()
        source = 'channel:local:default:viewer'
        location = {k:watch[k] for k in ('watchId','revision')}
        location['deliveryKey'] = 'actual-inbound'
        body = {'text':'PRIVATE_INBOUND','conversation_id':'CONV_FIXTURE'}
        self.event('turn_start', turn=9, ts=born, inputs=[{'source':source, 'id':location['deliveryKey'],
                                                        'created_at':born,'message':body}])
        state = self.event_file.parent
        (state/'local').mkdir(exist_ok=True)
        archive = {'scope':'user','account':'default','peer':'viewer','raw':body,'at':int(born*1000)}
        cfg.append_jsonl(state/'local/messages.jsonl', archive)
        trace = Trace(state/'trace')
        def prompt(variant):
            header = '[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)'
            section = ('## 跨渠道工作检查（只在匹配场景使用，当前请求优先）\n'
                       f'经验编号：{self.mid}。版本：{revision or watch["revision"]}。')
            if variant == 'complete':
                section = next(part for part in prompts.turn_prefix(self.home, self.record).split('\n\n')
                               if part.startswith('## 跨渠道工作检查'))
                if revision is not None:
                    section = section.replace(f'版本：{watch["revision"]}。',
                                              f'版本：{revision}。', 1)
            return header + '\n\nYou are Chat `chat-local-default`.\n\n' + section
        user = {'role':'user','content':f'[message] source: {source}\ntarget: {SELF}\nmessage:\n'
                                         +json.dumps(body,ensure_ascii=False,indent=2)}
        first = trace.request({'input':[{'role':'developer','content':prompt(first_variant)},user]},
                              'input', 54, step=54, inputs=[user])
        q = first
        if reply_variant is not None:
            trace.response(first,True,status='completed',output=[])
            q = trace.request({'input':[{'role':'developer','content':prompt(reply_variant)},user]},
                              'input', 55, step=55, inputs=[])
        args = {'target':source,'source':SELF,'message':{'text':reply_text,'conversation_id':'CONV_FIXTURE'}}
        trace.response(q,True,status='completed',output=[{'type':'function_call','name':'message','call_id':'send-1','arguments':json.dumps(args)}])
        trace.tool_result(55 if q != first else 54,'send-1',json.dumps({'ok':True,'accepted':True,'id':'reply-1','target':source}))
        if store:
            deliver(self.home, {'id':'reply-1','channel':'local','account':'default','peer':'viewer',**args})
        if before_close:
            cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':9}))
            before_close(location)
        time.sleep(.015)
        self.event('turn_end', turn=9, status='replied', ts=time.time())
        self.start(10, 'audit-wake')
        return location

    def test_adoption_rejects_marker_only_first_request_with_real_reply_evidence(self):
        watch = self.install_shared()
        loc = self.candidate_evidence(watch, first_variant='marker-only', reply_variant='complete')
        audited = self.tool('audit_adoption', loc)
        self.assertEqual(audited['input'], 'archived_local_user')
        self.assertEqual(audited['reply'], 'persisted_in_original_conversation')
        self.assertEqual(audited['context'], 'absent_in_first_request')
        self.assertNotEqual(audited['application'], 'needs_review_of_actual_change')

    def test_adoption_rejects_marker_only_reply_request_with_real_first_request(self):
        watch = self.install_shared()
        loc = self.candidate_evidence(watch, first_variant='complete', reply_variant='marker-only')
        audited = self.tool('audit_adoption', loc)
        self.assertEqual(audited['input'], 'archived_local_user')
        self.assertEqual(audited['reply'], 'persisted_in_original_conversation')
        self.assertEqual(audited['context'], 'verified_in_first_request')
        self.assertEqual(len(audited['outputs']), 1)
        self.assertFalse(audited['outputs'][0]['checkInReplyRequest'])
        self.assertNotEqual(audited['application'], 'needs_review_of_actual_change')

    def test_adoption_keeps_complete_first_and_reply_requests_reviewable(self):
        watch = self.install_shared()
        loc = self.candidate_evidence(watch, first_variant='complete', reply_variant='complete')
        audited = self.tool('audit_adoption', loc)
        self.assertEqual(audited['input'], 'archived_local_user')
        self.assertEqual(audited['reply'], 'persisted_in_original_conversation')
        self.assertEqual(audited['context'], 'verified_in_first_request')
        self.assertEqual(len(audited['outputs']), 1)
        self.assertTrue(audited['outputs'][0]['checkInReplyRequest'])
        self.assertEqual(audited['application'], 'needs_review_of_actual_change')

    def test_adoption_requires_one_formal_prefix_and_one_complete_section(self):
        watch = self.install_shared()
        import hashlib
        import importlib
        import sys
        sys.path.insert(0, str(PROJECT/'plugins/internal/growth'))
        check_reply = importlib.import_module('check_reply')
        section = next(part for part in prompts.turn_prefix(self.home, self.record).split('\n\n')
                       if part.startswith('## 跨渠道工作检查')).strip('\n')
        heading = '[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)'
        formal = heading + '\n\nYou are Chat `chat-local-default`.\n\n' + section
        exact = '[message] exact local input'
        class ReaderStub:
            def __init__(self, blobs):
                self.blobs = blobs
        reader = ReaderStub({
            'a': {'role':'developer','content':formal},
            'b': {'role':'developer','content':formal.replace('下一句/步：ACTION', '下一句/步：CONFLICT')},
            'u': {'role':'user','content':exact},
            'e': {'role':'developer','content':heading + '\n\nYou are Chat `chat-local-other`.\n\n' + section},
        })
        expected = hashlib.sha256(section.encode()).hexdigest()
        self.assertTrue(check_reply.has_rule(reader, {'list':['a']}, self.mid,
                                            watch['revision'], expected_sha=expected))
        self.assertTrue(check_reply.has_rule(reader, {'list':['a','u']}, self.mid,
                                            watch['revision'], expected_sha=expected, exact=exact))
        self.assertFalse(check_reply.has_rule(reader, {'list':['u','a']}, self.mid,
                                             watch['revision'], expected_sha=expected, exact=exact))
        self.assertFalse(check_reply.has_rule(reader, {'list':['a','u','u']}, self.mid,
                                             watch['revision'], expected_sha=expected, exact=exact))
        self.assertFalse(check_reply.has_rule(reader, {'list':['e','u']}, self.mid,
                                             watch['revision'], expected_sha=expected, exact=exact))
        self.assertFalse(check_reply.has_rule(reader, {'list':['a','b']}, self.mid,
                                             watch['revision'], expected_sha=expected))
        self.assertFalse(check_reply.has_rule(reader, {'list':['a','a']}, self.mid,
                                             watch['revision'], expected_sha=expected))

        detached = {'role':'developer','content':section}
        no_section = {'role':'developer','content':heading + '\n\nnot a practice section'}
        reader.blobs.update({'c':no_section, 'd':detached})
        self.assertFalse(check_reply.has_rule(reader, {'list':['c','d']}, self.mid,
                                             watch['revision'], expected_sha=expected))
        def text_block(text):
            return {'type':'input_text','text':text}
        blocks = [text_block(formal), text_block(section)]
        reader.blobs.update({
            'h': {'role':'developer','content':blocks},
            'j': {'role':'user','content':[text_block(exact)]},
            'k': {'role':'system','content':heading + '\n\nYou are Chat `chat-local-other`.'},
            'l': {'role':'user','content':formal},
        })
        for name, keys, inputs, first, verified in (
            ('historical envelope duplicate',['j','a','u'],['u'],True,False),
            ('detached second content block',['h','u'],['u'],True,False),
            ('wrong line without a practice section',['k','a','u'],['u'],True,False),
            ('prefix is not a current input',['a','u'],['a','u'],True,False),
            ('native user-role note',['l','u'],['u'],True,True),
            ('native user-role historical note',['l','u'],[],False,True),
        ):
            with self.subTest(name=name):
                self.assertIs(check_reply.has_rule(reader, {'list':keys,'inputs':inputs}, self.mid,
                                                   watch['revision'], expected_sha=expected,
                                                   exact=exact, current_only=first), verified)

    def test_versioned_adoption_rejects_when_current_memory_proof_is_unavailable(self):
        watch = self.install_shared()
        loc = self.candidate_evidence(watch, first_variant='complete', reply_variant='complete')
        memory = self.home/'plugins/internal/memory/cli.py'
        memory.write_text(memory.read_text().replace('if argv == [\"shared_current_proof\"]:', 'if False and argv == [\"shared_current_proof\"]:'))
        audited = self.tool('audit_adoption', loc)
        self.assertEqual(audited['context'], 'absent_in_first_request')
        self.assertEqual(audited['reply'], 'persisted_in_original_conversation')
        self.assertFalse(audited['outputs'][0]['checkInReplyRequest'])
        self.assertNotEqual(audited['application'], 'needs_review_of_actual_change')

    def test_adoption_review_persists_concrete_change_not_feedback(self):
        watch = self.install_shared()
        loc = self.candidate_evidence(watch)
        text = 'Separated the receipt from later visibility in the first sentence.'
        args = {**loc,'kind':'reply_wording','replyId':'reply-1','change':text}
        self.assertEqual(self.tool('adoption_report',{'watchId':watch['watchId']})['status'],'not_recorded')
        audited = self.tool('audit_adoption',loc)
        self.assertEqual(audited['application'],'needs_review_of_actual_change')
        self.assertEqual(audited['feedback'],'unknown')
        self.tool('record_adoption',{**args,'replyId':'wrong'},error='does not match')
        report = self.tool('record_adoption',args)
        self.assertEqual(report['status'],'reviewed_application')
        self.assertEqual(report['change'],text)
        self.assertEqual(report['firstRequestSha256'],audited['firstRequestSha256'])
        self.assertEqual(report['feedback'],'unknown')
        self.assertEqual(report,self.tool('record_adoption',args))
        self.tool('record_adoption',{**args,'change':'different'},error='different record')
        self.assertEqual(report,self.tool('adoption_report',{'watchId':watch['watchId']}))
        self.assertEqual(self.tool('adoption_status')['status'],'closed')
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('用户反馈未知',prefix)
        self.assertNotIn(text,prefix)
        self.assertNotIn('PRIVATE_',json.dumps(report))
        self.tool('adoption_report', {'watchId':watch['watchId']},agent='agent:chat-another',error='scoped')

    def transfer_case(self, *, mark=True):
        watch = self.install_shared()
        config = self.plugin/'state/config.json'
        config.write_text(json.dumps({'resultEvidencePractice':{k:watch[k] for k in ('memoryId','revision')}}))
        loc = self.candidate_evidence(watch)
        record = {**loc,'replyId':'reply-1','kind':'reply_decision','change':'PRIVATE_DETAIL'}
        if mark:
            data = config.read_text()
            config.write_text('{}')
            self.tool('record_adoption',{**record,'check':'verify_result_separately'},error='must be configured')
            config.write_text(data)
            self.tool('record_adoption',{**record,'check':'incorrect'},error='optional check')
            rec = self.tool('record_adoption',{**record,'check':'verify_result_separately'})
            self.assertEqual(rec['check'],'verify_result_separately')
            self.tool('record_adoption',record,error='different record')
        else:
            self.tool('record_adoption',record)
        rows = cfg.read_jsonl(self.event_file)
        rows[-1]['ts'] = time.time()
        self.event_file.write_text(''.join(json.dumps(row)+'\n' for row in rows))
        args = {'watchId':watch['watchId']}
        if not mark:
            self.tool('arm_adoption_transfer',{**args,'check':'verify_result_separately'},error='current matching reviewed reply decision')
            return args
        pending = self.tool('arm_adoption_transfer',{**args,'check':'verify_result_separately'})
        self.assertEqual(pending['status'],'ready')
        self.assertNotIn('把真实应用带到下一步',prompts.turn_prefix(self.home,self.record))
        self.end(10)
        return args

    def test_generic_reply_decision_cannot_project_specific_result_check(self):
        self.transfer_case(mark=False)

    def test_adoption_transfer_requires_actual_section_and_current_version(self):
        from multi_freehand.runtime import messages
        args = self.transfer_case()
        base = self.event_file.parent
        trace = Trace(base/'trace')
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        heading = '[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)\n\n'
        for turn, variant in [(11,'echo'),(12,'missing_version'),(13,'real')]:
            time.sleep(.02)
            row = {'source':SELF,'id':'transfer-'+str(turn),'description':'核对已复核应用带入下一轮','message':args}
            self.event('turn_start',turn=turn,ts=time.time(),inputs=[row])
            cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':turn}))
            prefix = prompts.turn_prefix(self.home,self.record)
            self.assertIn('独立只读查证',prefix)
            self.assertNotIn('PRIVATE_',prefix)
            self.assertNotIn('独立只读查证',prompts.turn_prefix(self.home,{**self.record,'id':'chat-other'}))
            user = {'role':'user','content':messages.render_delivery_text({**row,'target':SELF})}
            formal = prefix
            if variant=='echo':
                user_echo = {'role':'assistant','content':heading+prefix}
                formal = 'You are Chat `'+LOCAL+'`.'
                echo = [user_echo]
            else:
                echo = []
            if variant=='missing_version':
                formal = '\n\n'.join(b for b in formal.split('\n\n') if not b.startswith('## 跨渠道工作检查'))
            q = trace.request({'input':[{'role':'developer','content':heading+formal},user,*echo]},
                              'input',turn,step=turn,inputs=[user])
            trace.response(q,True,status='completed',output=[])
            stamp = json.loads(trace.requests.read_text().splitlines()[-1])['ts']
            cfg.append_jsonl(journal,{'kind':'model_call','turn':turn,'request':q,'ts':stamp,'status':'completed'})
            if variant!='real':
                self.tool('verify_adoption_transfer',args,error='Cannot verify transfer')
            else:
                result = self.tool('verify_adoption_transfer',args)
                self.assertEqual(result['status'],'verified_in_first_request')
                self.assertEqual(result['verifiedIn']['request'],q)
                self.assertNotIn('独立只读查证',prompts.turn_prefix(self.home,self.record))
                self.assertEqual(self.tool('adoption_report',args)['feedback'],'unknown')
            self.end(turn)

    def test_adoption_transfer_does_not_project_on_mixed_expired_or_stale(self):
        args = self.transfer_case()
        start = {'id':'wake','source':'plugin:router'}
        user = {'id':'user','source':'channel:local:default:viewer'}
        state_path = self.plugin/'state/state.json'
        saved = json.loads(state_path.read_text())
        for turn, label in enumerate(('mixed','other_chat','revoked','negative','expired','ready'),11):
            with self.subTest(label=label):
                rows = [start] if label not in ('mixed','other_chat') else [start,user if label=='mixed' else {
                    'id':'other','source':'agent:chat-other'}]
                state = json.loads(json.dumps(saved))
                if label=='negative': state['adoptionReviews'][args['watchId']]['feedback']='negative'
                if label=='expired':
                    state['adoptionTransfer']['armedAt']-=31*60*1000
                    state['adoptionTransfer']['expiresMs']-=31*60*1000
                state_path.write_text(json.dumps(state))
                self.shared_path.write_text(json.dumps({**self.shared,'sharedPractice':None} if label=='revoked' else self.shared))
                time.sleep(.015)
                self.event('turn_start',turn=turn,ts=time.time(),inputs=rows)
                cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':turn}))
                self.assertEqual('把真实应用带到下一步' in prompts.turn_prefix(self.home,self.record),label=='ready')
                self.end(turn)

    def test_real_arrival_cue_then_targeted_post_close_review(self):
        watch = self.install_shared()
        earlier = watch['sinceMs']/1000
        self.emit_candidate('earlier',earlier+.001,earlier+.002,n=88)
        def active(loc):
            prefix = prompts.turn_prefix(self.home,self.record)
            self.assertIn('本地真实入站的单次续行',prefix)
            self.assertIn(loc['deliveryKey'],prefix)
            self.assertNotIn('PRIVATE_INBOUND',prefix)
            self.assertNotIn('CONV_FIXTURE',prefix)
            self.tool('audit_adoption',loc,error='internal work turn')
            archive = self.event_file.parent/'local/messages.jsonl'
            saved = archive.read_bytes()
            archive.unlink()
            self.assertNotIn('本地真实入站的单次续行',prompts.turn_prefix(self.home,self.record))
            archive.write_bytes(saved)
        loc = self.candidate_evidence(watch,before_close=active)
        self.assertEqual(self.tool('adoption_status')['deliveryKey'],'earlier')
        self.end(10)
        self.start(11,'targeted-self',source=SELF,description='核验已发生的本地真实回复',message=loc)
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('投递 actual-inbound',prefix)
        self.assertNotIn('投递 earlier',prefix)
        self.assertEqual(self.tool('adoption_status')['deliveryKey'],'actual-inbound')
        self.tool('audit_adoption',{**loc,'deliveryKey':'earlier'},error='matching current')
        self.assertEqual(self.tool('audit_adoption',loc)['application'],'needs_review_of_actual_change')
        self.end(11)
        self.start(12,'stale-self',source=SELF,description='核验已发生的本地真实回复',message={**loc,'revision':'a'*64})
        self.assertNotIn('投递 actual-inbound',prompts.turn_prefix(self.home,self.record))
        self.tool('audit_adoption',loc,error='another adoption watch or revision')

    def test_adoption_review_does_not_turn_receipt_into_reply_or_old_context_into_new(self):
        watch = self.install_shared()
        loc = self.candidate_evidence(watch,revision='b'*64,store=False)
        audited = self.tool('audit_adoption',loc)
        args = {**loc,'kind':'reply_decision','replyId':'reply-1','change':'Explained verified status before uncertainty.'}
        self.assertEqual(audited['reply'],'unverified')
        self.assertEqual(audited['context'],'absent_in_first_request')
        self.tool('record_adoption',args,error='incomplete')
        self.assertEqual(self.tool('adoption_status')['status'],'review_ready')
        self.tool('audit_adoption',{**loc,'revision':'b'*64},error='practice revision')

    def feedback_fixture(self):
        watch = self.install_shared()
        phrase = 'A distinctive reply sentence'
        loc = self.candidate_evidence(watch,reply_text=phrase)
        self.tool('record_adoption',{**loc,'kind':'reply_wording','replyId':'reply-1','change':'An actual wording change.'})
        self.end(10)
        return watch,phrase

    def feedback_arrival(self, key, body, source='channel:local:default:viewer', mixed=False):
        now = time.time()
        self.emit_candidate(key,now,now,n=20,body=body,source=source,mixed=mixed)
        self.start(21,'review-feedback')

    def test_explicit_feedback_targets_original_reply_and_mixed_feedback_is_visible(self):
        watch,phrase = self.feedback_fixture()
        args = {'watchId':watch['watchId'],'feedbackDeliveryKey':'explicit-positive','outcome':'positive'}
        self.feedback_arrival('explicit-positive',{'text':'PRIVATE_POSITIVE', 'conversation_id':'CONV_FIXTURE','reply_to':'reply-1'})
        first = self.tool('record_adoption_feedback',args)
        self.assertEqual(first['source']['link'],'explicit_reply_reference')
        self.assertEqual(first,self.tool('record_adoption_feedback',args))
        self.tool('record_adoption_feedback',{**args,'outcome':'negative'},error='different review')
        self.assertIn('明确正向反馈',prompts.turn_prefix(self.home,self.record))
        self.end(21)
        self.feedback_arrival('quoted-negative',{'text':'PRIVATE_NEGATIVE: '+phrase,'conversation_id':'CONV_FIXTURE'})
        out = self.tool('record_adoption_feedback',{**args,'feedbackDeliveryKey':'quoted-negative','outcome':'negative','quote':phrase})
        self.assertEqual(out['feedback'],'mixed')
        self.assertEqual(out['source']['link'],'unique_exact_reply_quote')
        report = self.tool('adoption_report',{'watchId':watch['watchId']})
        self.assertEqual(len(report['feedbackSources']),2)
        self.assertNotIn(phrase,json.dumps(report))
        self.assertNotIn('PRIVATE_',json.dumps(report))
        self.assertIn('正反两种明确反馈',prompts.turn_prefix(self.home,self.record))

    def test_feedback_refuses_conversation_only_wrong_reply_wrong_peer_and_reused_quote(self):
        watch,phrase = self.feedback_fixture()
        args = {'watchId':watch['watchId'],'outcome':'negative'}
        base = {'text':'PRIVATE_NEGATIVE: '+phrase,'conversation_id':'CONV_FIXTURE'}
        cases = [('no-reference',base,{},'Same conversation'),
                 ('wrong-reply',{**base,'reply_to':'other'},{},'another reply'),
                 ('wrong-conversation',{**base,'conversation_id':'OTHER_CID','reply_to':'reply-1'},{},'original conversation'),
                 ('fake-batch',{**base,'reply_to':'reply-1'},{'mixed':True},'later, single user'),
                 ('wrong-peer',{**base,'reply_to':'reply-1'},{'source':'channel:local:default:other'},'original local peer')]
        for key,body,more,msg in cases:
            self.feedback_arrival(key,body,**more)
            self.tool('record_adoption_feedback',{**args,'feedbackDeliveryKey':key},error=msg)
            self.end(21)
        deliver(self.home,{'id':'another-reply','source':SELF,'target':'channel:local:default:viewer',
                           'channel':'local','account':'default','peer':'viewer',
                           'message':{'text':phrase,'conversation_id':'CONV_FIXTURE'}})
        time.sleep(.003)
        self.feedback_arrival('repeated-quote',{**base,'text':'Another explicit review: '+phrase})
        self.tool('record_adoption_feedback',{**args,'feedbackDeliveryKey':'repeated-quote','quote':phrase},error='uniquely identify')
        self.end(21)
        self.feedback_arrival('repeated-marked-quote',{**base,'text':'What about “'+phrase+'”? '})
        self.assertEqual(self.tool('adoption_feedback_candidate',{'watchId':watch['watchId']})['status'],
                         'no_reference_verified_in_retained_window')
        self.assertEqual(self.tool('adoption_report',{'watchId':watch['watchId']})['feedback'],'unknown')

    def test_feedback_reference_seen_next_work_turn_can_be_skipped_without_classification(self):
        watch,phrase = self.feedback_fixture()
        args = {'watchId':watch['watchId']}
        q = '「'+phrase+'」 is a quotation, not necessarily a review. PRIVATE_FOLLOWUP'
        self.feedback_arrival('reference-only',{'text':q,'conversation_id':'CONV_FIXTURE'})
        before = {p:p.read_bytes() for p in self.plugin.glob('state/*.json')}
        self.assertTrue(before)
        found = self.tool('adoption_feedback_candidate',args)
        self.assertEqual(found['status'],'review_ready')
        self.assertEqual(found['deliveryKey'],'reference-only')
        self.assertEqual(found['link'],'unique_exact_reply_quote')
        self.assertNotIn('outcome',found)
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('待看一条明确引用',prefix)
        self.assertIn('reference-only',prefix)
        self.assertNotIn(phrase,prefix)
        self.assertNotIn('PRIVATE_FOLLOWUP',prefix)
        self.assertEqual(before,{p:p.read_bytes() for p in before})
        loc = {**args,'feedbackDeliveryKey':'reference-only'}
        self.tool('skip_adoption_feedback_candidate',{**loc,'feedbackDeliveryKey':'another-reference'},error='currently verified')
        skipped = self.tool('skip_adoption_feedback_candidate',loc)
        self.assertEqual(skipped,self.tool('skip_adoption_feedback_candidate',loc))
        self.assertEqual(self.tool('adoption_feedback_candidate',args)['status'],'no_reference_verified_in_retained_window')
        self.assertNotIn('待看一条明确引用',prompts.turn_prefix(self.home,self.record))
        self.assertEqual(self.tool('adoption_report',args)['feedback'],'unknown')

    def test_feedback_discovery_uses_scope_and_uniqueness_and_excludes_consumed_entries(self):
        watch,phrase = self.feedback_fixture()
        args = {'watchId':watch['watchId']}
        base = {'text':f'“{phrase}” PRIVATE_NOTE','conversation_id':'CONV_FIXTURE'}
        for key,body,more in [('wrong-conv',{**base,'conversation_id':'elsewhere'},{}),
                              ('wrong-ref',{**base,'reply_to':'not-original'},{}),
                              ('other-peer',base,{'source':'channel:local:default:other'}),
                              ('mixed-batch',base,{'mixed':True}),
                              ('unmarked',{**base,'text':phrase}, {})]:
            self.feedback_arrival(key,body,**more)
            self.assertEqual(self.tool('adoption_feedback_candidate',args)['status'],'no_reference_verified_in_retained_window')
            self.end(21)
        self.feedback_arrival('right-ref',{**base,'text':'PRIVATE_REVIEW','reply_to':'reply-1'})
        self.assertEqual(self.tool('adoption_feedback_candidate',args)['link'],'explicit_reply_reference')
        self.tool('record_adoption_feedback',{**args,'feedbackDeliveryKey':'right-ref','outcome':'negative'})
        self.assertEqual(self.tool('adoption_feedback_candidate',args)['status'],'no_reference_verified_in_retained_window')
        self.end(21)
        self.start(22,'real-user',source='channel:local:default:viewer')
        self.tool('adoption_feedback_candidate',args,error='local internal work turn')
        self.assertNotIn('待看一条明确引用',prompts.turn_prefix(self.home,self.record))
        self.tool('adoption_feedback_candidate',args,agent='agent:chat-other',error='scoped to the local Chat')

    def test_ending_projection_reports_previous_nonrouter_final_step_separately(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        self.event('turn_start',turn=12,ts=100.,inputs=[{'id':'task-return','source':'agent:task-42'}])
        self.event('tool_end',ts=101.,tool='bash')
        self.event('expect_gate',ts=102.)
        self.event('turn_end',turn=12,ts=104.,status='replied',summary='HIDDEN_FINAL_LINE')
        for row in ({'kind':'model_call','turn':646,'request':98,'status':'completed','ts':101.},
                    {'kind':'tool_call','turn':646,'ts':101.1},
                    {'kind':'model_call','turn':647,'request':99,'status':'completed','ts':103.},
                    {'kind':'assistant','turn':647,'text':'HIDDEN_FINAL_LINE','ts':103.}):
            cfg.append_jsonl(journal,row)
        self.start(13,'nudge',source=SELF,description='核验上一轮终止观测')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':1,'expectGateEvents':1,
                    'modelRequest':99,'modelStep':647,'finalOutput':'text_no_tool_calls'}
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('上一完整轮的终止观测',prefix)
        self.assertIn(json.dumps(expected,separators=(',',':')),prefix)
        self.assertNotIn('HIDDEN_FINAL_LINE',prefix)
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        self.tool('verify_ending',{**expected,'wholeTurnToolResults':True},error='Does not match')
        self.end(13)
        self.start(14,'real-user',source='channel:local:default:viewer')
        self.assertNotIn('终止观测',prompts.turn_prefix(self.home,self.record))
        self.tool('verify_ending',expected,error='Does not match')

    def test_ending_review_from_coordinator_reads_only_own_channel(self):
        other = 'chat-github-fixture'
        record = {'id':other,'kind':'chat','channel':'github','account':'fixture'}
        cfg.write_agent_record(self.home,record)
        base = self.home/'states'/other
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        events = base/'events.jsonl'
        own = 'agent:'+other
        for row in ({'kind':'turn_start','turn':3,'ts':100},
                    {'kind':'turn_end','turn':3,'ts':104,'status':'replied','summary':'hidden'},
                    {'kind':'turn_start','turn':4,'ts':105,'inputs':[{'id':'work','source':SELF,
                                                                  'description':'核验上一轮终止观测'}]}):
            cfg.append_jsonl(events,{**row,'agent':own})
        cfg.running_path(self.home,other).write_text(json.dumps({'turn':4}))
        cfg.append_jsonl(journal,{'kind':'model_call','ts':103,'turn':71,'request':72,'status':'completed'})
        cfg.append_jsonl(journal,{'kind':'assistant','ts':103.001,'turn':71,'text':'hidden'})
        expected = {'workerTurn':3,'workerEnd':'replied','wholeTurnToolResults':0,'expectGateEvents':0,
                    'modelRequest':72,'modelStep':71,'finalOutput':'text_no_tool_calls'}
        self.assertIn(json.dumps(expected,separators=(',',':')),prompts.turn_prefix(self.home,record))
        self.assertEqual(self.tool('verify_ending',expected,agent=own),{'verified':True,**expected})
        self.tool('verify_ending',expected,error='Does not match')
        body = events.read_text()
        events.write_text(body.replace('"source": "'+SELF+'"','"source": "agent:chat-other"'))
        self.assertNotIn('上一完整轮的终止观测',prompts.turn_prefix(self.home,record))

    def test_terminal_provider_rate_limit_is_not_text_and_requires_matching_trace(self):
        base = self.event_file.parent
        trace = base/'trace'
        trace.mkdir()
        idx = trace/'requests.jsonl'
        detail = 'Deployment exceeded token rate limit.'
        marker = 'PRIVATE_PROVIDER_PAYLOAD'
        src = {'kind':'request','n':9,'step':18,'ts':101.0}
        ret = {'kind':'response','n':9,'ts':103.95,'ok':False,'status':400,'error_type':'HTTPStatusError',
               'error':json.dumps({'error':{'code':'-4309','message':f'{marker}: rate_limit_exceeded - {detail}'}})}
        earlier = [{**src,'n':8,'step':17,'ts':100.2},{**ret,'n':8,'ts':100.5,'ok':True,'status':'completed'}]
        summaries = {'400':'example.invalid answered HTTP 400: '+detail,
                     '429':'example.invalid is limiting requests from this account (HTTP 429), still after retrying for 5s: '+detail}
        for i, (label, entries, summary, worker, verified) in enumerate((
            ('explicit-400', earlier+[src,ret], summaries['400'], 'error', True),
            ('explicit-429', [src,{**ret,'status':429,'error':json.dumps({'error':{'code':'rate_limit_exceeded','message':detail}})}],
             summaries['429'], 'error', True),
            ('arbitrary-400', [src,{**ret,'error':ret['error'].replace('-4309','validation_error')}],summaries['400'],'error',False),
            ('ambiguous-dupe', [src,ret,{**ret,'ts':103.96}],summaries['400'],'error',False),
            ('not-last-request', [src,ret,{**src,'n':10,'ts':103.98}],summaries['400'],'error',False),
            ('wrong-worker', [src,ret],summaries['400'],'replied',False),
            ('mismatch-summary', [src,ret],summaries['400'].replace('Deployment','Another request'),'error',False),
            ('outside-end-window', [src,{**ret,'ts':103.} ],summaries['400'],'error',False),
            ('failed-transport-not-http', [src,{**ret,'error_type':'TimeoutError'}],summaries['400'],'error',False),
            ('has-output', [src,{**ret,'output':[]}],summaries['400'],'error',False),
        )):
            with self.subTest(label=label):
                self.event_file.write_text('')
                idx.write_text(''.join(json.dumps(r)+'\n' for r in entries))
                self.event('turn_start',turn=12,ts=100.0,inputs=[{'id':'old','source':SELF}])
                self.event('turn_end',turn=12,ts=104.0,status=worker,summary=summary)
                self.start(13,'check')
                prefix = prompts.turn_prefix(self.home,self.record)
                self.assertNotIn(marker,prefix)
                self.assertNotIn('example.invalid',prefix)
                self.assertEqual('provider_rate_limit_no_output' in prefix,verified)
                if verified:
                    expected = {'workerTurn':12,'workerEnd':'error','wholeTurnToolResults':0,'expectGateEvents':0,
                                'modelRequest':9,'modelStep':18,'finalOutput':'provider_rate_limit_no_output'}
                    self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
                else:
                    self.assertIn('"finalOutput":"unverified"',prefix)

    def test_ending_recheck_recovers_a_prefix_observation_after_journal_and_event_growth(self):
        journal = self.event_file.parent/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        self.event('turn_start',turn=12,ts=100.,inputs=[{'id':'old','source':SELF}])
        self.event('tool_end',ts=101.)
        self.event('turn_end',turn=12,ts=104.,status='replied',summary='OLD_ASSISTANT_TEXT')
        for row in ({'kind':'model_call','turn':647,'request':99,'status':'completed','ts':103.},
                    {'kind':'assistant','turn':647,'text':'OLD_ASSISTANT_TEXT','ts':103.}):
            cfg.append_jsonl(journal,row)
        self.start(13,'nudge')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':1,'expectGateEvents':0,
                    'modelRequest':99,'modelStep':647,'finalOutput':'text_no_tool_calls'}
        compact = json.dumps(expected,separators=(',',':'))
        self.assertIn(compact,prompts.turn_prefix(self.home,self.record))
        cfg.append_jsonl(journal,{'kind':'tool_result','ts':200.,'turn':648,'result':'F'*(530*1024)})
        self.assertNotIn(compact,prompts.turn_prefix(self.home,self.record))
        self.assertIn('"finalOutput":"unverified"',prompts.turn_prefix(self.home,self.record))
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        self.event('tool_end',result='G'*(280*1024))
        self.assertNotIn('上一完整轮的终止观测',prompts.turn_prefix(self.home,self.record))
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        for args in ({**expected,'modelRequest':98},{**expected,'modelStep':648},
                     {**expected,'wholeTurnToolResults':True},{**expected,'wholeTurnToolResults':0}):
            self.tool('verify_ending',args,error='Does not match')
        self.end(13)
        self.start(14,'mixed',extra=[{'id':'real-user','source':'channel:local:default:viewer'}])
        self.tool('verify_ending',expected,error='Does not match')
        self.end(14)
        self.start(15,'new-work')
        self.tool('verify_ending',expected,error='Does not match')

    def test_ending_recheck_respects_cap_and_incomplete_log(self):
        journal = self.event_file.parent/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        self.event('turn_start',turn=12,ts=100.)
        self.event('turn_end',turn=12,ts=104.,status='replied',summary='OLD_TEXT')
        for row in ({'kind':'model_call','turn':647,'request':99,'status':'completed','ts':103.},
                    {'kind':'assistant','turn':647,'text':'OLD_TEXT','ts':103.}):
            cfg.append_jsonl(journal,row)
        self.start(13,'nudge')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':0,'expectGateEvents':0,
                    'modelRequest':99,'modelStep':647,'finalOutput':'text_no_tool_calls'}
        cfg.append_jsonl(journal,{'kind':'tool_result','ts':200.,'turn':648,'result':'F'*(530*1024)})
        original_size = journal.stat().st_size
        with journal.open('ab') as stream:
            stream.write(b'{"kind":"partial"')
        self.tool('verify_ending',expected,error='Does not match')
        with journal.open('r+b') as stream:
            stream.truncate(original_size)
        self.assertTrue(self.tool('verify_ending',expected)['verified'])
        cfg.append_jsonl(journal,{'kind':'tool_result','ts':201.,'turn':648,'result':'F'*(2048*1024)})
        self.tool('verify_ending',expected,error='Does not match')

    def test_ending_recheck_will_not_use_old_model_evidence_after_worker_number_reuse(self):
        journal = self.event_file.parent/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        for worker_at, step, request, phrase in ((100.,647,99,'OLD_TEXT'), (120.,648,100,'NEW_TEXT')):
            self.event('turn_start',turn=12,ts=worker_at)
            cfg.append_jsonl(journal,{'kind':'model_call','turn':step,'request':request,
                                     'status':'completed','ts':worker_at+3.})
            cfg.append_jsonl(journal,{'kind':'assistant','turn':step,'text':phrase,'ts':worker_at+3.})
            self.event('turn_end',turn=12,ts=worker_at+4.,status='replied',summary=phrase)
        self.start(13,'work-after-restart')
        base = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':0,'expectGateEvents':0,
                'finalOutput':'text_no_tool_calls'}
        cfg.append_jsonl(journal,{'kind':'tool_result','ts':200.,'turn':649,'result':'F'*(530*1024)})
        self.tool('verify_ending',{**base,'modelRequest':99,'modelStep':647},error='Does not match')
        expected = {**base,'modelRequest':100,'modelStep':648}
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})

    def test_channel_endings_uses_fixed_cutoff_and_separate_router_scope(self):
        self.event('turn_start',turn=13,ts=200.,inputs=[{'id':'work','source':'plugin:router'}])
        cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':13}))
        def add_chat(cid,channel):
            cfg.write_agent_record(self.home,{'id':cid,'kind':'chat','channel':channel,'account':'PRIVATE_ACCOUNT'})
            path = cfg.events_path(self.home,cid)
            journal = path.parent/'session/log/journal.jsonl'
            return path,journal
        path,journal=add_chat('chat-bili-mock','bili')
        journal.parent.mkdir(parents=True)
        def complete(turn,start,end,source,tool=False):
            for row in ({'kind':'turn_start','ts':start,'inputs':[{'id':'PRIVATE_ID','source':source}]},
                        *([{'kind':'tool_end','ts':start+.25}] if tool else []),
                        {'kind':'turn_end','ts':end,'status':'replied','summary':'PRIVATE_REPLY'}):
                cfg.append_jsonl(path,{**row,'agent':'agent:chat-bili-mock','turn':turn})
            for row in ({'kind':'model_call','request':turn,'status':'completed'},
                        {'kind':'assistant','text':'PRIVATE_REPLY'}):
                cfg.append_jsonl(journal,{**row,'turn':turn,'ts':end-.2})
        complete(7,100.,110.,'plugin:router')
        complete(8,120.,130.,'channel:bili:PRIVATE_ACCOUNT:PRIVATE_PEER',tool=True)
        complete(9,190.,210.,'plugin:router')
        add_chat('chat-qq-first','qq'); add_chat('chat-qq-second','qq')
        audit = self.tool('audit_channel_endings')
        self.assertEqual(audit['cutoffWorkerTurn'],13)
        self.assertEqual(audit['cutoffAt'],200.)
        self.assertEqual(audit['channels']['bili']['latestCompleted']['workerTurn'],8)
        self.assertEqual(audit['channels']['bili']['latestCompleted']['wholeTurnToolResults'],1)
        self.assertEqual(audit['channels']['bili']['latestRouterCompleted']['workerTurn'],7)
        self.assertEqual(audit['channels']['bili']['latestRouterCompleted']['finalOutput'],'text_no_tool_calls')
        self.assertEqual(audit['channels']['qq']['binding'],'ambiguous')
        self.assertEqual(audit['channels']['lark']['binding'],'unavailable')
        self.assertNotIn('PRIVATE_',json.dumps(audit))
        prefix = prompts.turn_prefix(self.home,self.record)
        for hidden in ('PRIVATE_REPLY','PRIVATE_ID','PRIVATE_PEER','latestRouterCompleted'):
            self.assertNotIn(hidden,prefix)
        self.assertFalse(list(self.plugin.glob('state/*.json')))
        self.tool('audit_channel_endings',{'channel':'bili'},error='takes no arguments')
        self.tool('audit_channel_endings',agent='agent:chat-bili-mock',error='local Router-only')
        self.end(13)
        self.start(14,'router-plus-user',extra=[{'id':'local-input','source':'channel:local:default:viewer'}])
        self.tool('audit_channel_endings',error='local Router-only')

    def test_channel_tool_offers_only_projects_timestamp_bound_native_declarations_in_explicit_audit(self):
        from unittest.mock import patch

        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        self.event('turn_start',turn=12,ts=100.,inputs=[{'id':'PRIVATE_OLD','source':'plugin:router'}])
        tool = {'type':'function','name':'PRIVATE_tool','parameters':{'description':'PRIVATE_schema'}}
        with patch('multi_freehand.runtime.calltrace.time.time', side_effect=[101.,102.,103.,104.]):
            first = trace.request({'tools':[tool],'input':[{'text':'PRIVATE_input'}]},'input',6,step=32)
            trace.response(first,False,status=429)
            last = trace.request({'tools':[tool],'tool_choice':'none','input':[]},'input',6,step=32)
            trace.response(last,True,status='completed',output=[])
        cfg.append_jsonl(journal,{'kind':'model_call','turn':32,'request':last,'status':'completed','ts':104.})
        cfg.append_jsonl(journal,{'kind':'assistant','turn':32,'text':'PRIVATE_REPLY','ts':104.01})
        self.event('turn_end',turn=12,ts=105.,status='replied',summary='PRIVATE_REPLY')
        self.event('turn_start',turn=12,ts=106.,inputs=[{'id':'PRIVATE_NEW','source':'plugin:router'}])
        cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':12}))
        getter = lambda: self.tool('audit_channel_tool_offers')['channels']['local']['latestCompleted']
        view = getter()
        self.assertEqual(view['startedAt'],100.)
        self.assertEqual(view['finalOutput'],'text_no_tool_calls')
        self.assertEqual(view['toolOffer'], {'status':'bound_to_turn',
            'firstAttempt':{'status':'verified_frame','modelRequest':first,'modelStep':32,
                            'declaredTools':1,'toolChoice':'unspecified','nativeSuccess':False},
            'lastAttempt':{'status':'verified_frame','modelRequest':last,'modelStep':32,
                           'declaredTools':1,'toolChoice':'none','nativeSuccess':True}})
        self.assertNotIn('PRIVATE_',json.dumps(view))
        self.assertNotIn('toolOffer',self.tool('audit_channel_endings')['channels']['local']['latestCompleted'])
        self.assertNotIn('declaredTools',prompts.turn_prefix(self.home,self.record))
        self.assertFalse(list(self.plugin.glob('state/*.json')))
        self.tool('audit_channel_tool_offers',{'channel':'qq'},error='takes no arguments')
        self.tool('audit_channel_tool_offers',agent='agent:chat-tieba-mock',error='local Router-only')
        original = trace.blobs.read_text()
        trace.blobs.write_text(original.replace('PRIVATE_schema','PRIVATE_altered',1))
        self.assertEqual(getter()['toolOffer']['status'],'request_binding_unverified')
        trace.blobs.write_text(original)
        native_original = trace.requests.read_text()
        trace.requests.write_text(native_original + native_original.splitlines()[-1]+'\n')
        self.assertEqual(getter()['toolOffer']['status'],'request_binding_unverified')
        trace.requests.write_text(native_original)
        self.start(13,'mixed',extra=[{'source':'channel:local:default:viewer','id':'private'}])
        self.tool('audit_channel_tool_offers',error='local Router-only')

    def test_explicit_older_tool_frames_do_not_widen_ordinary_audit(self):
        from unittest.mock import patch

        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        self.event('turn_start',turn=12,ts=100.,inputs=[{'id':'wake-old','source':'plugin:router'}])
        frame = {'tools':[{'type':'function','name':'PRIVATE_tool'}],'input':[]}
        with patch('multi_freehand.runtime.calltrace.time.time', side_effect=[101.,102.,103.,104.]):
            first = trace.request(frame,'input',6,step=32)
            trace.response(first,True,status='completed',output=[])
            last = trace.request(frame,'input',7,step=33)
            trace.response(last,True,status='completed',output=[])
        cfg.append_jsonl(journal,{'kind':'model_call','turn':33,'request':last,'status':'completed','ts':104.})
        cfg.append_jsonl(journal,{'kind':'assistant','turn':33,'text':'PRIVATE_REPLY','ts':104.01})
        self.event('turn_end',turn=12,ts=105.,status='replied',summary='PRIVATE_REPLY')
        self.event('turn_start',turn=13,ts=106.,inputs=[{'id':'wake-now','source':'plugin:router'}])
        cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':13}))
        original = trace.blobs.read_bytes()
        MiB = 1024*1024
        def shift(window_mib, *, duplicate=False):
            with trace.blobs.open('wb') as f:
                f.write(original)
                f.seek(window_mib*MiB,1)  # Sparse bytes, not parsed: diagnostics select exact digest rows.
                f.write(b'\n')
                if duplicate:
                    f.write(original)
        def audit(options=None):
            return self.tool('audit_channel_tool_offers',options)['channels']['local']['latestCompleted']
        def statuses(view):
            return [view['toolOffer'][k]['status'] for k in ('firstAttempt','lastAttempt')]

        shift(33)
        normal, older = audit(), audit({'olderFrames':True})
        self.assertEqual(statuses(normal), ['unverified']*2)
        self.assertEqual(statuses(older), ['verified_frame']*2)
        for field, n in [('firstAttempt',first),('lastAttempt',last)]:
            actual = older['toolOffer'][field]
            self.assertEqual((actual['declaredTools'],actual['toolChoice'],actual['modelRequest']),
                             (1,'unspecified',n))
        def without_offer(view):
            return {k:v for k,v in view.items() if k!='toolOffer'}
        self.assertEqual(without_offer(normal), without_offer(older))
        self.assertEqual(without_offer(normal),self.tool('audit_channel_endings')['channels']['local']['latestCompleted'])
        self.assertNotIn('PRIVATE_',json.dumps(older))
        self.assertNotIn('declaredTools',prompts.turn_prefix(self.home,self.record))
        self.assertFalse(list(self.plugin.glob('state/*.json')))
        for options in ({'olderFrames':False},{'olderFrames':1},{'olderFrames':True,'channel':'local'}):
            self.tool('audit_channel_tool_offers',options,error='takes no arguments')
        self.tool('audit_channel_endings',{'olderFrames':True},error='takes no arguments')
        self.tool('audit_channel_tool_offers',{'olderFrames':True},agent='agent:chat-other',error='local Router-only')

        shift(65)
        self.assertEqual(statuses(audit({'olderFrames':True})), ['unverified']*2)
        shift(33,duplicate=True)
        self.assertEqual(audit({'olderFrames':True})['toolOffer']['status'],'request_binding_unverified')
        shift(33)
        with trace.blobs.open('r+b') as f:
            f.write(original.replace(b'PRIVATE_tool',b'PRIVATE_fake'))
        self.assertEqual(audit({'olderFrames':True})['toolOffer']['status'],'request_binding_unverified')
        shift(33)
        with trace.requests.open('ab') as f:
            # Keep a valid shifted JSONL window but remove the original request binding from it.
            f.write((b'{"kind":"tool_result"}'+b' '*1024+b'\n')*513)
        self.assertEqual(audit({'olderFrames':True})['toolOffer']['status'],'request_binding_unverified')
        self.start(14,'mixed',extra=[{'source':'channel:local:default:viewer','id':'private'}])
        self.tool('audit_channel_tool_offers',{'olderFrames':True},error='local Router-only')

    def test_one_concrete_pending_comparison_needs_the_actual_formal_prefix(self):
        from multi_freehand.runtime import messages

        now = time.time()
        baseline = self.artifact.with_name('growth-channel-endings-20261220.json')
        baseline.write_text(json.dumps({'cutoffAt':now-25,'channels':{'local':{'latestCompleted':{
            'workerTurn':4,'endedAt':now-30,'wholeTurnToolResults':0,'finalOutput':'text_no_tool_calls'}}}}))
        self.event('turn_start',turn=5,ts=now-20,inputs=[{'id':'old','source':'plugin:router'}])
        self.event('tool_end',tool='bash',ts=now-19)
        self.event('turn_end',turn=5,ts=now-18,status='replied',summary='PRIVATE')
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        cfg.append_jsonl(journal,{'kind':'model_call','turn':5,'request':5,'ts':now-19.5,'status':'completed'})
        cfg.append_jsonl(journal,{'kind':'assistant','turn':5,'ts':now-19.4,'text':'PRIVATE'})
        self.event('turn_start',turn=6,ts=now-10,inputs=[{'id':'register','source':'plugin:router'}])
        cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':6}))
        armed = self.tool('arm_endings_comparison')
        self.assertEqual(armed['status'],'ready')
        self.assertEqual(armed,self.tool('arm_endings_comparison'))
        args = {'workId':armed['workId']}
        self.assertNotIn(armed['workId'],prompts.turn_prefix(self.home,self.record))
        self.tool('finish_endings_comparison',args,error='No matching ready')
        self.event('turn_end',turn=6,ts=now-9,status='replied')
        trace = Trace(base/'trace')
        inbound = {'source':SELF,'id':'follow','description':'完成已登记的渠道收尾对照','message':args}
        fixture = {'source':'agent:task-42','id':'unrelated-done','message':{'done':True}}

        def step(n, stamp, mix=None):
            rows = [fixture,inbound]+([mix] if mix else [])
            self.event('turn_start',turn=n,ts=stamp,inputs=rows)
            cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':n}))
            applied = prompts.turn_prefix(self.home,self.record)
            return applied, rows

        pending, _ = step(7,now-7,mix={'source':'channel:local:default:viewer','id':'person'})
        self.assertNotIn(armed['workId'],pending)
        self.event('turn_end',turn=7,ts=now-6,status='replied')
        pending,rows = step(6,now-5)
        self.assertIn(armed['workId'],pending)
        self.assertNotIn('PRIVATE',pending)
        kept = baseline.read_bytes()
        baseline.write_bytes(kept+b' ')
        self.assertNotIn(armed['workId'],prompts.turn_prefix(self.home,self.record))
        self.tool('finish_endings_comparison',args,error='No matching ready')
        baseline.write_bytes(kept)
        self.tool('finish_endings_comparison',args,error='Cannot verify')
        user = [{'role':'user','content':messages.render_delivery_text({**r,'target':SELF})} for r in rows]
        note = {'role':'developer','content':'[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)\n\n'+pending}
        initial = trace.request({'messages':[note,*user]},'messages',7,step=7,inputs=user)
        trace.response(initial,True,status='completed',output=[])
        response = json.loads(trace.requests.read_text().splitlines()[-1])
        cfg.append_jsonl(journal,{'kind':'model_call','turn':7,'request':initial,'ts':response['ts'],'status':'completed'})
        done = self.tool('finish_endings_comparison',args)
        self.assertEqual(done['status'],'completed')
        self.assertEqual(done['verifiedIn']['request'],initial)
        self.assertEqual(done['verifiedIn']['workerTurn'],6)
        self.assertEqual(done['verifiedIn']['deliveryKey'],'unrelated-done')
        self.assertEqual(done['verifiedIn']['workTriggerDeliveryKey'],'follow')
        self.assertEqual(done['changes'][0]['classification'],'work_recorded')
        self.assertEqual(done,self.tool('finish_endings_comparison',args))
        self.assertNotIn(armed['workId'],prompts.turn_prefix(self.home,self.record))

    def test_shared_read_checks_real_request_and_never_uses_user_echo_as_prefix(self):
        watch = self.install_shared()
        self.end(8)
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        router_text = 'PRIVATE_WORK_INPUT'
        inbound = {'source':'plugin:router','id':'real-work','message':{'text':router_text}}
        header = '[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)\n\nYou are Chat `'+LOCAL+'`.\n\n'
        rule = next(s for s in prompts.turn_prefix(self.home,self.record).split('\n\n')
                    if s.startswith('## 跨渠道工作检查'))
        self.assertIn(watch['revision'],rule)

        def start_work(turn, prefix, echo=False):
            from multi_freehand.runtime import messages
            row = {**inbound, **({'attachment':{'copy':rule}} if echo else {})}
            self.event('turn_start',turn=turn,ts=time.time()-.001,inputs=[row])
            cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':turn}))
            user = {'role':'user','content':messages.render_delivery_text({**row,'target':SELF})}
            note = {'role':'user','content':header+prefix}
            initial = trace.request({'messages':[note,user]},'messages',turn,step=turn,inputs=[user])
            trace.response(initial,True,status='completed',output=[])
            response = json.loads(trace.requests.read_text().splitlines()[-1])
            cfg.append_jsonl(journal,{'kind':'model_call','turn':turn,'request':initial,'ts':response['ts'],'status':'completed'})
            return initial

        n = start_work(25,rule)
        result = self.tool('verify_shared_read')
        self.assertEqual(result['status'],'verified_in_first_request')
        self.assertEqual(result['request'],n)
        self.assertEqual(result['workerTurn'],25)
        self.assertNotIn('PRIVATE_',json.dumps(result))
        self.tool('verify_shared_read',{'agent':'chat-other'},error='No arguments')
        self.end(25)
        start_work(26,'No shared section',echo=True)
        self.assertEqual(self.tool('verify_shared_read')['status'],'current_version_not_verified_in_prefix')
        self.end(26)
        self.start(27,'actual-user',source='channel:local:default:viewer')
        self.tool('verify_shared_read',error='own-channel work turn')

    def test_three_completed_empty_replies_distinct_from_text_and_rate_limit(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        now = time.time()
        self.event('turn_start',turn=12,ts=now-1,inputs=[{'id':'old','source':'plugin:router'}])
        cfg.append_jsonl(journal,{'kind':'turn_prefix','turn':67,'ts':now-.1})
        opaque = {'type':'reasoning','id':'fixture','content':[],'summary':[],
                  'encrypted_content':'PRIVATE_EMPTY_RETRY_CANARY'}
        empty = {'type':'message','role':'assistant','status':'completed',
                 'content':[{'type':'output_text','text':''}]}
        for step in (68,69,70):
            time.sleep(.003)
            n = trace.request({'input':[]}, 'input', step, step=step)
            trace.response(n,True,status='completed',output=[opaque,empty] if step!=69 else [])
            at = json.loads(trace.requests.read_text().splitlines()[-1])['ts']
            cfg.append_jsonl(journal,{'kind':'model_call','turn':step,'request':n,'status':'completed','ts':at})
        failure = ('the model returned no assistant text or tool calls in 3 consecutive responses; '
                   'no final answer was received')
        self.event('turn_end',turn=12,ts=now+1,status='error',summary=failure)
        self.event('turn_start',turn=13,ts=now+2,inputs=[{'id':'work','source':'plugin:router'}])
        cfg.running_path(self.home,LOCAL).write_text(json.dumps({'turn':13}))
        base_fields = {'workerTurn':12,'workerEnd':'error','wholeTurnToolResults':0,'expectGateEvents':0}
        verified = {**base_fields,'modelRequest':n,'modelStep':70,'finalOutput':'model_empty_retries_exhausted'}
        unknown = {**base_fields,'finalOutput':'unverified'}
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('三次模型请求都完成',prefix)
        self.assertNotIn('PRIVATE_EMPTY_RETRY_CANARY',prefix)
        self.assertNotIn(failure,prefix)
        self.assertEqual(self.tool('verify_ending',verified),{'verified':True,**verified})
        audit = self.tool('audit_channel_endings')['channels']['local']['latestCompleted']
        self.assertEqual(audit['finalOutput'],verified['finalOutput'])
        self.tool('verify_ending',{**verified,'modelRequest':n+1},error='Does not match')

        native_original = trace.requests.read_text()
        native = [json.loads(line) for line in native_original.splitlines()]
        log_original = journal.read_text()
        # A successful HTTP request may still have an unverifiable or nonempty response.
        call = {'type':'function_call','name':'fixture'}
        for variant in ([*native[:1],*native[2:]], [*native[:4],{**native[4],'step':-5},native[5]],
                        [*native[:5],{**native[5],'output':[trace.put(call)]}],
                        [*native[:5],{**native[5],'ok':False,'status':429}],
                        [*native[:5],{**native[5],'output':['9'*64]}],
                        [*native,{**native[5]}]):
            with self.subTest(size=len(variant),last=variant[-1].get('status')):
                trace.requests.write_text(''.join(json.dumps(v)+'\n' for v in variant))
                self.assertEqual(self.tool('verify_ending',unknown),{'verified':True,**unknown})
                self.assertNotIn('三次模型请求都完成',prompts.turn_prefix(self.home,self.record))
        trace.requests.write_text(native_original)
        rows = log_original.splitlines(keepends=True)
        journal.write_text(''.join(rows[1:]))
        self.assertEqual(self.tool('verify_ending',unknown),{'verified':True,**unknown})
        journal.write_text(log_original)
        cfg.append_jsonl(journal,{'kind':'tool_call','turn':70,'ts':now+.5})
        self.assertEqual(self.tool('verify_ending',unknown),{'verified':True,**unknown})
        journal.write_text(log_original)
        cfg.append_jsonl(journal,{'kind':'model_call','turn':71,'ts':now+2.,'result':'F'*(530*1024)})
        self.assertNotIn(verified['finalOutput'],prompts.turn_prefix(self.home,self.record))
        self.assertEqual(self.tool('verify_ending',verified),{'verified':True,**verified})
        self.end(13)
        self.start(14,'user',source='channel:local:default:viewer')
        self.assertNotIn('终止观测',prompts.turn_prefix(self.home,self.record))

    def test_verified_empty_after_tools_uses_exact_response_not_a_retry_or_missing_log(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        now = time.time()
        self.event('turn_start',turn=12,ts=now-1,inputs=[{'id':'task-return','source':'agent:task-42'}])
        self.event('tool_end',ts=now-.03,tool='bash')
        q = trace.request({'input':[]}, 'input', 68, step=68)
        trace.response(q,False,status=429)
        n = trace.request({'input':[]}, 'input', 68, step=68)
        trace.response(n,True,status='completed',output=[{'type':'message','status':'completed','role':'assistant',
                                                        'content':[{'type':'output_text','text':''}]}])
        at = json.loads(trace.requests.read_text().splitlines()[-1])['ts']
        cfg.append_jsonl(journal,{'kind':'model_call','turn':68,'request':n,'status':'completed','ts':at})
        self.event('turn_end',turn=12,ts=now+1,status='replied',summary='')
        self.start(13,'nudge',source=SELF,description='核验上一轮终止观测')
        verified = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':1,'expectGateEvents':0,
                    'modelRequest':n,'modelStep':68,'finalOutput':'empty_output_after_tools'}
        self.assertEqual(self.tool('verify_ending',verified),{'verified':True,**verified})
        self.assertIn('可验证的空输出',prompts.turn_prefix(self.home,self.record))
        original_requests = trace.requests.read_text()
        original_blobs = trace.blobs.read_text()
        unknown = {k:v for k,v in verified.items() if k not in ('modelRequest','modelStep')}
        unknown['finalOutput'] = 'unverified'
        for f,old,bad in ((trace.blobs,original_blobs,original_blobs.replace('"output_text"','"untracked_output"')),
                          (trace.requests,original_requests,original_requests.splitlines(keepends=True)[0]),
                          (trace.requests,original_requests,original_requests+original_requests.splitlines(keepends=True)[-1])):
            f.write_text(bad)
            self.assertEqual(self.tool('verify_ending',unknown),{'verified':True,**unknown})
            f.write_text(old)

    def test_ending_recheck_also_recovers_the_old_native_response_record(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        now = time.time()
        self.event('turn_start',turn=12,ts=now-1,inputs=[{'id':'old','source':SELF}])
        self.event('tool_end',ts=now-.02)
        n = trace.request({'input':[]}, 'input', 68, step=68)
        trace.response(n,True,status='completed',output=[])
        response = json.loads(trace.requests.read_text().splitlines()[-1])
        cfg.append_jsonl(journal,{'kind':'model_call','turn':68,'request':n,'status':'completed','ts':response['ts']})
        self.event('turn_end',turn=12,ts=now+1,status='replied',summary='')
        self.start(13,'nudge')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':1,'expectGateEvents':0,
                    'modelRequest':n,'modelStep':68,'finalOutput':'empty_output_after_tools'}
        self.assertIn('可验证的空输出',prompts.turn_prefix(self.home,self.record))
        cfg.append_jsonl(trace.requests,{'kind':'request','n':n+1,'noise':'F'*(530*1024)})
        self.assertNotIn('可验证的空输出',prompts.turn_prefix(self.home,self.record))
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        cfg.append_jsonl(trace.requests,response)
        self.tool('verify_ending',expected,error='Does not match')

    def test_older_content_blob_is_found_by_digest_without_projecting_other_blobs(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        empty = {'type':'message','status':'completed','role':'assistant',
                 'content':[{'type':'output_text','text':''}]}
        h = trace.put(empty)
        trace.put({'noise':'PRIVATE_UNRELATED'*70000})
        now = time.time()
        self.event('turn_start',turn=12,ts=now-1,inputs=[{'id':'task-return','source':'agent:task-42'}])
        self.event('tool_end',ts=now-.02,tool='bash')
        n = trace.request({'input':[]}, 'input', 68, step=68)
        trace.response(n,True,status='completed',output=[empty])
        at = json.loads(trace.requests.read_text().splitlines()[-1])['ts']
        cfg.append_jsonl(journal,{'kind':'model_call','turn':68,'request':n,'status':'completed','ts':at})
        self.event('turn_end',turn=12,ts=now+1,status='replied',summary='')
        self.start(13,'nudge')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':1,'expectGateEvents':0,
                    'modelRequest':n,'modelStep':68,'finalOutput':'empty_output_after_tools'}
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        self.assertEqual(trace.blobs.read_bytes().count(h.encode('ascii')),1)
        self.assertNotIn('PRIVATE_UNRELATED',prompts.turn_prefix(self.home,self.record))
        with trace.blobs.open('ab') as stream:
            stream.seek(0,os.SEEK_END)
            stream.truncate(stream.tell()+32*1024*1024)
            stream.write(b'\n')
        unknown = {k:v for k,v in expected.items() if k not in ('modelRequest','modelStep')}
        unknown['finalOutput'] = 'unverified'
        self.assertEqual(self.tool('verify_ending',unknown),{'verified':True,**unknown})

    def test_opaque_reasoning_with_empty_visible_text_is_not_a_plain_empty_response(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        now = time.time()
        self.event('turn_start',turn=12,ts=now-1,inputs=[{'id':'task-return','source':'agent:task-42'}])
        self.event('tool_end',ts=now-.02,tool='bash')
        n = trace.request({'input':[]}, 'input', 68, step=68)
        reasoning = {'id':'rs_fixture','type':'reasoning','content':[],'summary':[],
                     'encrypted_content':'PRIVATE_OPAQUE_METADATA_CANARY'}
        empty = {'id':'msg_fixture','type':'message','status':'completed','role':'assistant','phase':'final_answer',
                 'content':[{'type':'output_text','text':''}]}
        trace.response(n,True,status='completed',output=[reasoning,empty])
        original = trace.requests.read_text().splitlines(keepends=True)
        response = json.loads(original[-1]); at = response['ts']
        cfg.append_jsonl(journal,{'kind':'model_call','turn':68,'request':n,'status':'completed','ts':at})
        self.event('turn_end',turn=12,ts=now+1,status='replied',summary='')
        self.start(13,'nudge')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':1,'expectGateEvents':0,
                    'modelRequest':n,'modelStep':68,'finalOutput':'empty_visible_output_with_reasoning'}
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('空可见文本',prefix)
        self.assertNotIn('PRIVATE_OPAQUE_METADATA_CANARY',prefix)
        unknown = {k:v for k,v in expected.items() if k not in ('modelRequest','modelStep')}
        unknown['finalOutput'] = 'unverified'
        for output in ([reasoning], [reasoning,empty,{'type':'function_call','name':'fixture'}],
                       [{**reasoning,'summary':[{'type':'unknown'}]},empty],
                       [{**reasoning,'status':'in_progress'},empty],
                       [reasoning,{**empty,'content':[{'type':'refusal','refusal':'Fixture'}]}],
                       [reasoning,{**empty,'content':[{'type':'output_text','text':'Fixture'}]}]):
            with self.subTest(types=[b['type'] for b in output]):
                trace.requests.write_text(''.join(original[:-1])+json.dumps({**response,'output':[trace.put(v) for v in output]})+'\n')
                self.assertEqual(self.tool('verify_ending',unknown),{'verified':True,**unknown})

    def test_nonempty_trace_cannot_be_called_empty_when_journal_lacks_assistant(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        trace = Trace(base/'trace')
        now = time.time()
        self.event('turn_start',turn=12,ts=now-1,inputs=[{'id':'task-return','source':'agent:task-42'}])
        self.event('tool_end',ts=now-.02,tool='bash')
        n = trace.request({'input':[]}, 'input', 68, step=68)
        trace.response(n,True,status='completed',output=[{'type':'message','status':'completed','role':'assistant',
                                                        'content':[{'type':'output_text','text':'PRIVATE_FINAL'}]}])
        at = json.loads(trace.requests.read_text().splitlines()[-1])['ts']
        cfg.append_jsonl(journal,{'kind':'model_call','turn':68,'request':n,'status':'completed','ts':at})
        self.event('turn_end',turn=12,ts=now+1,status='replied',summary='')
        self.start(13,'nudge')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':1,'expectGateEvents':0,
                    'finalOutput':'unverified'}
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        self.assertNotIn('PRIVATE_FINAL',prompts.turn_prefix(self.home,self.record))

    def test_unusable_final_journal_never_substitutes_a_worker_summary(self):
        base = self.event_file.parent
        journal = base/'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True)
        self.event('turn_start',turn=12,ts=100.,inputs=[{'id':'task-return','source':'agent:task-42'}])
        self.event('turn_end',turn=12,ts=104.,status='replied',summary='LOG_MARKER')
        for row in ({'kind':'model_call','turn':14,'request':18,'status':'completed','ts':102.},
                    {'kind':'assistant','turn':14,'text':'WRONG_LOG_MARKER','ts':102.}):
            cfg.append_jsonl(journal,row)
        self.start(13,'nudge')
        expected = {'workerTurn':12,'workerEnd':'replied','wholeTurnToolResults':0,
                    'expectGateEvents':0,'finalOutput':'unverified'}
        self.assertEqual(self.tool('verify_ending',expected),{'verified':True,**expected})
        self.assertNotIn('LOG_MARKER',prompts.turn_prefix(self.home,self.record))
        self.end(13)
        self.start(14,'nudge-with-user',extra=[{'id':'mixed','source':'channel:local:default:viewer'}])
        self.assertNotIn('终止观测',prompts.turn_prefix(self.home,self.record))

    def test_adoption_self_check_can_arrive_with_task_return_but_not_user(self):
        self.install_shared()
        self.end(8)
        args = {'source':SELF,'description':'核验已发生的本地真实回复'}
        self.start(9,'follow',**args,extra=[{'source':'agent:task-2','id':'task-return'}])
        self.assertIn('成长链路：真实应用核验',prompts.turn_prefix(self.home,self.record))
        self.end(9)
        self.start(10,'follow-next',**args,extra=[{'source':'channel:local:default:viewer','id':'user-real'}])
        self.assertNotIn('成长链路：真实应用核验',prompts.turn_prefix(self.home,self.record))
