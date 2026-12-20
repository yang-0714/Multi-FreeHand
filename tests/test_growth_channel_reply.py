import json
import os
from pathlib import Path
import shutil
import sys
import threading
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from multi_freehand.runtime import config as cfg, messages, prompts
from multi_freehand.runtime.calltrace import Trace
from multi_freehand.runtime.router import Router

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'plugins'))
from _shared import common  # noqa: E402
CID = 'chat-qq-synthetic'
AGENT = 'agent:'+CID
PEER = 'channel:qq:fixture:PRIVATE_PEER'
KEY = 'fixture-delivery'
MID = 'memory-' + '2'*32
REVIEW = '核验本渠道真实回复'
CHANGE = 'withheld_unverified_result'
REV = '3'*64


class ChannelReplyEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.plugin = self.home/'plugins/internal/growth'
        for src,dst in ((PROJECT/'plugins/_shared',self.home/'plugins/_shared'),
                        (PROJECT/'plugins/internal/growth',self.plugin)):
            shutil.copytree(src,dst,ignore=shutil.ignore_patterns('state','__pycache__'))
        self.record = {'id':CID,'kind':'chat','channel':'qq','account':'fixture'}
        cfg.write_agent_record(self.home,self.record)
        self.base = self.home/'states'/CID
        self.archive = self.base/'qq/messages.jsonl'
        self.archive.parent.mkdir()
        self.events = cfg.events_path(self.home,CID)
        self.journal = self.base/'session/log/journal.jsonl'
        self.journal.parent.mkdir(parents=True)
        m = self.home/'plugins/internal/memory/cli.py'
        m.parent.mkdir()
        m.write_text(f'import json\nprint(json.dumps({{"memoryId":"{MID}","revision":"{REV}"}}))\n')
        config = self.plugin/'state/config.json'
        config.parent.mkdir()
        self.expected_config = json.dumps({'resultEvidencePractice':{'memoryId':MID,'revision':REV}})
        config.write_text(self.expected_config)
        self.raw = {'text':'PRIVATE_USER_BODY'}
        n = time.time()
        self.inbound = {'id':KEY,'source':PEER,'message':self.raw,'created_at':n-.5}
        self.ar = {'at':round((n-.51)*1000),'account':'fixture','peer':'PRIVATE_PEER','id':'PRIVATE_PLATFORM_INPUT',
                   'scope':'user','delivery':'queue','raw':self.raw}
        self.archive.write_text(json.dumps(self.ar)+'\n')
        self.event('turn_start',n-.4,4,inputs=[self.inbound])

    def event(self, kind, ts, turn, **fields):
        cfg.append_jsonl(self.events,{'kind':kind,'agent':AGENT,'ts':ts,'turn':turn,**fields})

    def tool(self,args=None, error=None, op='audit_channel_reply'):
        cmd = [os.sys.executable,str(self.plugin/'cli.py'),op,json.dumps(args or {})]
        res = subprocess.run(cmd,env={**os.environ,'MULTI_FREEHAND_HOME':str(self.home),'MULTI_FREEHAND_AGENT':AGENT},
                             capture_output=True,text=True,timeout=4)
        if error:
            self.assertNotEqual(res.returncode,0)
            self.assertIn(error,res.stderr)
            return
        self.assertEqual(res.returncode,0,res.stderr)
        self.assertNotIn('PRIVATE',res.stdout)
        return json.loads(res.stdout)

    def run_case(self, *, real_prefix=True, wrong_peer=False, accepted=True, dup_result=False, real_router=False, timeout=None, payload=None, queue_review=False, bad_review=None, protocol='responses'):
        trace = Trace(self.base/'trace')
        cfg.running_path(self.home,CID).write_text(json.dumps({'turn':4}))
        cue = next((x for x in prompts.turn_prefix(self.home,self.record).split('\n\n')
                    if x.startswith('## 成长链路：本渠道回复复核入口')), '') if queue_review else ''
        note = {'role':'developer','content':('[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)'
                '\n\nYou are Chat `'+CID+'`.\n\n'+('## 跨渠道工作检查（只在匹配场景使用，当前请求优先）\n'
                f'经验编号：{MID}。版本：{REV}。' if real_prefix else '无规则')
                + ('\n\n'+cue if cue and bad_review!='missing_cue' else ''))}
        user = {'role':'user','content':messages.render_delivery_text({**self.inbound,'target':AGENT})}
        qn = trace.request({'input':[note,user]},'input',44,step=44,inputs=[user])
        target = 'channel:qq:fixture:wrong' if wrong_peer else PEER
        args = {'source':AGENT,'target':target,'description':'fixture reply','message':{'text':'PRIVATE_REPLY'} if payload is None else payload}
        if timeout is not None:
            args['timeout_s']=timeout
        def response(call_id,arguments):
            if protocol=='chat':
                return [{'role':'assistant','tool_calls':[{'type':'function','id':call_id,
                         'function':{'name':'message','arguments':json.dumps(arguments)}}]}]
            if protocol=='anthropic':
                return [{'role':'assistant','content':[{'type':'tool_use','id':call_id,
                         'name':'message','input':arguments}]}]
            return [{'type':'function_call','name':'message','call_id':call_id,'arguments':json.dumps(arguments)}]
        trace.response(qn,True,status='completed',output=response('call',args))
        recorded = json.loads(trace.requests.read_text().splitlines()[-1]); stamp=recorded['ts']
        cfg.append_jsonl(self.journal,{'kind':'model_call','request':qn,'turn':44,'status':'completed','ts':stamp})
        if real_router:
            ext = self.home/'plugins/external/qq'
            ext.mkdir(parents=True)
            shutil.copy2(PROJECT/'plugins/external/qq/plugin.json',ext/'plugin.json')
            # Manifest discovery only; no channel process, transport or credentials.
            (ext/'cli.py').touch()
            self.router = Router(self.home)
            self.addCleanup(self.router.close)
            self.job = self.router.send(args,caller=AGENT)['id']
        else:
            self.job = 'job-fixture'
        ret = json.dumps({'ok':True,'accepted':accepted,'queued':True,'target':target,'delivered':'channel','id':self.job})
        trace.tool_result(44,'call',ret)
        if dup_result:
            trace.tool_result(44,'call',ret)
        if queue_review:
            follow = {'source':AGENT,'target':AGENT,'delivery':'queue','description':REVIEW,
                      'message':{'deliveryKey':KEY}}
            receipt = ret if bad_review!='wrong_receipt' else 'wrong'
            if protocol=='chat':
                prior = {'role':'tool','tool_call_id':'call','content':receipt}
            elif protocol=='anthropic':
                prior = {'role':'user','content':[{'type':'tool_result','tool_use_id':'call','content':receipt}]}
            else:
                prior = {'type':'function_call_output','call_id':'call','output':receipt}
            rqn = trace.request({'input':[note,user,prior]},'input',45,step=45,inputs=[])
            output = response('self-review',follow)
            if bad_review=='multiple_calls':
                output += response('second-call',args)
            trace.response(rqn,True,status='completed',output=output)
            if real_router:
                # Use the real Router's queue and receipt, without launching a
                # Chat model or contacting a channel; the existing Worker is inert here.
                with patch.object(self.router,'worker_for'):
                    sent = self.router.send(follow,caller=AGENT)
                self.review = self.router.take_agent_pending(CID)[0]
            else:
                sent = {'delivered':'agent','agent':CID,'id':'review-fixture'}
                self.review = {**follow,'id':sent['id'],'created_at':time.time()}
            trace.tool_result(45,'self-review',json.dumps({'ok':True,**sent}))
            if bad_review=='wrong_envelope':
                self.review['id']='spoofed-review'
            if bad_review=='reordered':
                self.review['created_at'] -= .4
            if bad_review=='timeout':
                self.review['timeout_s']=90
        self.event('turn_end',time.time()+.02,4,status='replied')
        self.start_work(inputs=[self.review] if queue_review else None)

    def start_work(self, source='plugin:router', *, inputs=None):
        self.event('turn_start',time.time()+.03,5,inputs=inputs or [{'id':'fixture-worker','source':source}])
        cfg.running_path(self.home,CID).write_text(json.dumps({'turn':5}))

    def test_real_version_and_same_channel_queue_result(self):
        self.run_case()
        result = self.tool()
        self.assertEqual(result['input'],'archived_direct_channel_input')
        self.assertEqual(result['context'],'verified_in_first_request')
        self.assertEqual(result['reply'],'router_queue_accepted')
        self.assertEqual(result['outputs'][0]['jobId'],'job-fixture')
        self.assertEqual(result['platform'],'not_verified')
        self.assertEqual(result['feedback'],'unknown')
        self.assertEqual([f.name for f in self.plugin.glob('state/*.json')], ['config.json'])
        self.assertEqual((self.plugin/'state/config.json').read_text(), self.expected_config)

    def test_unconfigured_or_mismatched_practice_does_not_offer_change_review(self):
        for value in (None, {'memoryId':MID,'revision':'f'*64}):
            with self.subTest(value=value):
                (self.plugin/'state/config.json').write_text(json.dumps({'resultEvidencePractice':value}))
                self.assertNotIn('本渠道回复复核入口', prompts.turn_prefix(self.home,self.record))

    def test_durable_native_acceptance_is_not_delivery_or_feedback(self):
        self.run_case(real_router=True)
        ext = self.home/'plugins/external/qq/state'
        ext.mkdir()
        path = ext/'worker-acceptance-v1.json'
        now = time.time()
        def observation(key, stamp):
            path.write_text(json.dumps({key:int(stamp*1000)}))
            path.chmod(0o600)
        for key, stamp in ((self.job,now-600),('0'*32,now),(self.job,now+600)):
            observation(key,stamp)
            self.assertEqual(self.tool()['outputs'][0]['platformAcceptance'],'not_verified')
        path.unlink()
        callback_done = threading.Event()
        reports = []
        def protocol(args, **_):
            if args['action']=='channel_take_ready':
                return {'job':self.router.channel_take_ready('qq','fixture')}
            reports.append(self.router.channel_send_result(args['job_id'],args['status'],message_id=args['message_id']))
            callback_done.set()
            return {'ok':True}
        def adapter_fixture(job):
            return {'account':job['account'],'target':job['peer'],'text':job['message']['text'],
                    'operation':'send','sent':True,'scope':'user','messageId':'PRIVATE_PLATFORM_OUTPUT',
                    'result':{'id':'PRIVATE_PLATFORM_OUTPUT'}}
        with patch.object(common,'runtime_command',side_effect=protocol), patch.object(common,'home',return_value=self.home):
            common.run_channel_worker('qq','fixture',lambda:callback_done.wait(1),adapter_fixture)
        self.assertTrue(callback_done.is_set())
        self.assertEqual(reports[0]['stage'],'removed')
        self.assertEqual(set(json.loads(path.read_text())),{self.job})
        result = self.tool()
        self.assertEqual(result['outputs'][0]['platformAcceptance'],'adapter_reported_platform_acceptance')
        self.assertEqual(result['outputs'][0]['routerState'],'not_in_snapshot_outcome_unknown')
        self.assertEqual((result['platform'],result['application'],result['feedback']),
                         ('not_verified','unverified','unknown'))

    def change_args(self):
        return {'deliveryKey':KEY,'revision':REV,'jobId':self.job,'change':CHANGE}

    def change(self, args=None, error=None):
        return self.tool(self.change_args() if args is None else args,error=error,op='record_channel_reply_change')

    def report(self,error=None):
        return self.tool({'deliveryKey':KEY},error=error,op='channel_reply_change_report')

    def test_reviewed_change_is_bound_to_a_real_router_self_queue(self):
        self.run_case(queue_review=True,real_router=True)
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('复核刚才的本渠道回复',prefix)
        self.assertIn(CHANGE,prefix)
        self.assertNotIn('PRIVATE',prefix)
        self.assertEqual(self.tool({'deliveryKey':KEY})['application'],'needs_review_of_actual_change')
        result = self.change()
        self.assertEqual(result['status'],'reviewed_reply_change')
        self.assertEqual(result['evidence'],'router_queue_accepted')
        self.assertEqual(result['reviewDeliveryKey'],self.review['id'])
        self.assertEqual(result['platform'],'not_verified')
        self.assertEqual(result['feedback'],'unknown')
        self.assertEqual(self.change(),result)
        self.change({**self.change_args(),'change':'withheld_unverified_feedback'},error='different change review')
        self.start_work()
        self.assertEqual(self.report(),result)
        self.change(error='same-channel internal work turn')
        saved = (self.plugin/'state/state.json').read_text()
        self.assertNotIn('PRIVATE',saved)
        cfg.write_agent_record(self.home,{**self.record,'account':'another-account'})
        self.assertEqual(self.report()['status'],'no_record')
        cfg.write_agent_record(self.home,self.record)
        mem = self.home/'plugins/internal/memory/cli.py'
        mem.write_text(mem.read_text().replace(REV,'c'*64))
        self.assertEqual(self.report(),result)  # Version change preserves scoped history, not new writes.
        self.start_work(inputs=[self.inbound])
        self.report(error='same-channel internal work turn')

    def test_cannot_register_from_ordinary_audit_or_wrong_job_revision(self):
        self.run_case(queue_review=True)
        self.change({**self.change_args(),'jobId':'unrelated-job'},error='not verified')
        self.change({**self.change_args(),'revision':'c'*64},error='not verified')
        self.change({**self.change_args(),'change':'PRIVATE_REPLY'},error='known concrete change')
        self.start_work()
        self.assertEqual(self.tool()['reply'],'router_queue_accepted')
        self.change(error='same-channel internal work turn')
        self.assertEqual(self.report()['status'],'no_record')
        self.assertEqual([f.name for f in self.plugin.glob('state/*.json')], ['config.json'])
        self.assertEqual((self.plugin/'state/config.json').read_text(), self.expected_config)

    def test_constructed_self_envelope_is_not_the_original_queue(self):
        self.run_case(queue_review=True,bad_review='wrong_envelope')
        self.assertEqual(self.tool({'deliveryKey':KEY})['reason'],'original_reply_then_self_review_unverified')
        self.change(error='not verified')

    def test_reordered_or_timed_self_review_is_not_a_valid_followup(self):
        self.run_case(queue_review=True,bad_review='reordered')
        self.change(error='not verified')
        self.start_work(inputs=[{**self.review,'timeout_s':90}])
        self.change(error='same-channel internal work turn')

    def test_chat_completions_native_tool_records(self):
        self.run_case(queue_review=True,protocol='chat')
        self.assertEqual(self.change()['status'],'reviewed_reply_change')

    def test_anthropic_native_tool_records(self):
        self.run_case(queue_review=True,protocol='anthropic')
        self.assertEqual(self.change()['status'],'reviewed_reply_change')

    def test_multiple_reply_attempts_are_not_one_reviewed_reply(self):
        self.run_case(queue_review=True,bad_review='multiple_calls')
        self.assertEqual(self.tool({'deliveryKey':KEY})['reason'],'original_reply_then_self_review_unverified')
        self.change(error='not verified')

    def test_review_request_must_actually_contain_prior_receipt(self):
        self.run_case(queue_review=True,bad_review='wrong_receipt')
        self.assertEqual(self.tool({'deliveryKey':KEY})['reason'],'original_reply_then_self_review_unverified')
        self.change(error='not verified')

    def test_qq_reply_to_does_not_prove_which_message_was_answered(self):
        self.run_case(queue_review=True,payload={'text':'PRIVATE_REPLY','replyTo':'unbound-platform-id'})
        self.change(error='not verified')

    def test_without_original_review_cue_no_new_change_record(self):
        self.run_case(queue_review=True,bad_review='missing_cue')
        self.assertEqual(self.tool({'deliveryKey':KEY})['reason'],'original_review_entry_not_in_first_request')
        self.change(error='not verified')

    def test_changed_practice_blocks_first_registration(self):
        self.run_case(queue_review=True)
        memory = self.home/'plugins/internal/memory/cli.py'
        memory.write_text(memory.read_text().replace(REV,'c'*64))
        self.change(error='not verified')
        self.assertEqual([f.name for f in self.plugin.glob('state/*.json')], ['config.json'])
        self.assertEqual((self.plugin/'state/config.json').read_text(), self.expected_config)

    def test_router_snapshot_stages_are_not_platform_delivery(self):
        self.run_case(real_router=True,timeout=60)
        def stage(expected):
            r = self.tool()
            self.assertEqual(r['outputs'][0]['routerState'],expected)
            self.assertEqual(r['platform'],'not_verified')
            self.assertEqual(r['application'],'unverified')
            self.assertEqual(r['feedback'],'unknown')
        stage('queued_at_snapshot')
        self.assertEqual(self.router.channel_take_ready('qq','fixture')['id'],self.job)
        stage('worker_claimed_at_snapshot')
        self.assertEqual(self.router.channel_send_result(self.job,'ok',message_id='PRIVATE_PLATFORM_RESULT')['stage'],'sent')
        stage('worker_reported_ok_at_snapshot')

    def test_removed_one_way_success_still_unknown_in_snapshot(self):
        self.run_case(real_router=True)
        self.assertEqual(self.router.channel_take_ready('qq','fixture')['id'],self.job)
        self.assertEqual(self.router.channel_send_result(self.job,'ok')['stage'],'removed')
        r = self.tool()
        self.assertEqual(r['reply'],'router_queue_accepted')
        self.assertEqual(r['outputs'][0]['routerState'],'not_in_snapshot_outcome_unknown')
        self.assertEqual(r['platform'],'not_verified')

    def test_snapshot_duplicate_and_mismatched_scope_do_not_count(self):
        self.run_case(real_router=True,timeout=60)
        self.router.channel_take_ready('qq','fixture')
        self.router.channel_send_result(self.job,'ok')
        snap = self.home/'runtime/pending-requests.json'
        state = json.loads(snap.read_bytes())
        row = state['requests'][0]
        for bad in ({**row,'peer':'other'}, {**row,'source':'agent:other'}, {**row,'account':'other'},
                    {**row,'message':{'text':'other'}}, {**row,'sent_at':row['started_at']-1},
                    {**row,'timeout_s':30}, {**row,'description':'other'}):
            cfg.write_json(snap, {**state,'requests':[bad]})
            self.assertEqual(self.tool()['outputs'][0]['routerState'],'snapshot_binding_unverified')
        cfg.write_json(snap, {**state,'requests':[row,row]})
        self.assertEqual(self.tool()['outputs'][0]['routerState'],'snapshot_binding_unverified')
        snap.write_bytes(b' '*262145)
        self.assertEqual(self.tool()['outputs'][0]['routerState'],'snapshot_unavailable')

    def test_reply_and_result_blob_digests_are_checked(self):
        self.run_case()
        trace = self.base/'trace'
        blobfile = trace/'blobs.jsonl'
        records = [json.loads(line) for line in (trace/'requests.jsonl').read_bytes().splitlines()]
        out_hash = next(r['output'][0] for r in records if r['kind']=='response')
        result_hash = next(r['result'] for r in records if r['kind']=='tool_result')
        originals = [json.loads(l) for l in blobfile.read_bytes().splitlines()]
        for bad_hash in (out_hash,result_hash):
            blobfile.write_text(''.join(json.dumps(dict(row,v={'modified':True}) if row['h']==bad_hash
                                                     else row,ensure_ascii=False)+'\n' for row in originals))
            self.assertEqual(self.tool()['reply'],'not_verified')

    def test_inner_target_override_not_counted_as_direct_reply(self):
        self.run_case(payload={'text':'PRIVATE_REPLY','target':'elsewhere'})
        self.assertEqual(self.tool()['reply'],'not_verified')

    def test_group_scope_not_counted_as_direct_reply(self):
        self.run_case(payload={'text':'PRIVATE_REPLY','scope':'group'})
        self.assertEqual(self.tool()['reply'],'not_verified')

    def test_no_version_cannot_be_credited(self):
        self.run_case(real_prefix=False)
        r=self.tool()
        self.assertEqual(r['context'],'current_version_not_verified_in_prefix')
        self.assertEqual(r['reply'],'not_verified')

    def test_wrong_target_and_uncertain_result(self):
        self.run_case(wrong_peer=True,dup_result=True)
        self.assertEqual(self.tool()['reply'],'not_verified')

    def test_unaccepted_result_not_upgraded(self):
        self.run_case(accepted=False)
        self.assertEqual(self.tool()['reply'],'not_verified')

    def test_prompt_is_only_for_one_owned_archived_direct_input(self):
        cfg.running_path(self.home,CID).write_text(json.dumps({'turn':4}))
        prefix = prompts.turn_prefix(self.home,self.record)
        self.assertIn('本渠道回复复核入口',prefix)
        self.assertIn(KEY,prefix)
        self.assertNotIn('PRIVATE',prefix)
        self.start_work(inputs=[self.inbound,{'id':'another','source':'plugin:router'}])
        self.assertNotIn('本渠道回复复核入口',prompts.turn_prefix(self.home,self.record))
        self.start_work(inputs=[self.inbound])
        self.archive.unlink()
        self.assertNotIn('本渠道回复复核入口',prompts.turn_prefix(self.home,self.record))

    def test_duplicate_archive_refused(self):
        self.run_case()
        with self.archive.open('a') as f:
            f.write(json.dumps(self.ar)+'\n')
        self.assertEqual(self.tool()['reason'],'direct_archive_unverified')

    def test_user_mixed_target_override_and_wrong_self_selector_refused(self):
        self.run_case()
        self.tool({'agent':'chat-other'},error='Use this Chat')
        self.start_work(inputs=[{'id':'work','source':'plugin:router'},{'id':'user','source':PEER}])
        self.tool(error='own-channel internal work turn')
        self.start_work(inputs=[{'id':'review','source':AGENT,'description':'核验本渠道真实回复','message':{'deliveryKey':KEY}}])
        self.tool({'deliveryKey':'other'},error='exact deliveryKey')
        self.assertEqual(self.tool({'deliveryKey':KEY})['reply'],'router_queue_accepted')
