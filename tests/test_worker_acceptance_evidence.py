import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_freehand.runtime import config as cfg
from multi_freehand.runtime.router import Router

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'plugins'))
from _shared import common, worker_receipts as wr  # noqa: E402


class WorkerAcceptanceEvidence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.key = '0123456789abcdef0123456789abcdef'

    def case(self, channel):
        peer = '90476851'
        job = {'id':self.key, 'channel':channel, 'account':'fixture', 'peer':peer,
               'source':'agent:chat-fixture', 'target':f'channel:{channel}:fixture:{peer}',
               'message':{'text':'PRIVATE_TEXT'}}
        native = {'lark':{'data':{'message_id':'om_71932'}}, 'bili':{'msg_key':71932},
                  'qq':{'id':'71932'}, 'tieba':{'msgId':71932,'messageId':'71932','channel':'im',
                                               'toUserType':0,'toUid':peer}}[channel]
        receipt = {'account':'fixture','target':peer,'text':'PRIVATE_TEXT','operation':'send',
                   'sent':True,'messageId':'om_71932' if channel=='lark' else '71932','result':native}
        if channel == 'qq':
            receipt['scope'] = 'user'
        return job, receipt

    def test_four_adapter_shapes_save_only_job_and_time(self):
        when = time.time()
        for ch in wr.CHANNELS:
            job, receipt = self.case(ch)
            self.assertTrue(wr.observe(self.home,ch,'fixture',job,receipt),ch)
            path = wr._path(self.home,ch)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            s = path.read_text()
            self.assertEqual(set(json.loads(s)),{self.key})
            for text in ('PRIVATE_TEXT','chat-fixture','fixture'):
                self.assertNotIn(text,s)
            self.assertIs(type(json.loads(s)[self.key]),int)
            self.assertEqual(wr.lookup(self.home,ch,self.key,when),'adapter_reported_platform_acceptance')
            self.assertEqual(wr.lookup(self.home,ch,'0'*32,when),'not_verified')
            self.assertEqual(wr.lookup(self.home,ch,self.key,when+60),'not_verified')

    def test_rejects_generic_worker_ok_and_native_ids_without_fresh_provenance(self):
        for ch in wr.CHANNELS:
            job, receipt = self.case(ch)
            for value in ({'sent':True},{**receipt,'messageId':None},{**receipt,'result':{'id':'synthetic-job'}},
                          {**receipt,'result':{**receipt['result'],'code':-1}}, {**receipt,'sent':'true'},
                          {**receipt,'replayed':True},{**receipt,'target':'other'},{**receipt,'account':'other'},
                          {**receipt,'parts':[]},{**receipt,'idempotencyKey':'present'}):
                self.assertFalse(wr.observe(self.home,ch,'fixture',job,value),(ch,value))
            for other in ({**job,'id':'invented'}, {**job,'peer':'someone_else'},
                          {**job,'message':{**job['message'],'target':'evil'}},
                          {**job,'message':{**job['message'],'image':'https://example.invalid'}}):
                self.assertFalse(wr.observe(self.home,ch,'fixture',other,receipt),ch)
        job, receipt = self.case('qq')
        self.assertFalse(wr.observe(self.home,'qq','fixture',job,{**receipt,'scope':'group'}))
        self.assertFalse(wr.observe(self.home,'qq','fixture',job,{**receipt,'scope':None}))
        self.assertFalse(wr.observe(self.home,'qq','fixture',{**job,'message':{'text':'PRIVATE_TEXT','replyTo':'else'}},receipt))
        self.assertFalse((self.home/'plugins').exists())

    def test_prunes_by_age_and_count_without_refreshing_retries(self):
        job, receipt = self.case('bili')
        clock = time.time_ns()
        with patch.object(wr,'MAX_ENTRIES',2), patch.object(wr.time,'time_ns',return_value=clock) as stamp:
            self.assertTrue(wr.observe(self.home,'bili','fixture',job,receipt))
            path = wr._path(self.home,'bili')
            first = path.read_bytes()
            stamp.return_value += 100_000_000
            self.assertTrue(wr.observe(self.home,'bili','fixture',job,receipt))
            self.assertEqual(path.read_bytes(),first)
            for key in ('1'*32,'2'*32):
                stamp.return_value += 100_000_000
                self.assertTrue(wr.observe(self.home,'bili','fixture',{**job,'id':key},receipt))
            self.assertNotIn(self.key,json.loads(path.read_text()))
            stamp.return_value += (wr.TTL_MS+1)*1_000_000
            self.assertEqual(wr.lookup(self.home,'bili','2'*32,clock/1e9),'not_verified')
            self.assertTrue(wr.observe(self.home,'bili','fixture',{**job,'id':'3'*32},receipt))
            self.assertEqual(set(json.loads(path.read_text())),{'3'*32})

    def test_invalid_snapshot_and_replaced_path_cannot_prove_acceptance(self):
        job, receipt = self.case('bili')
        self.assertTrue(wr.observe(self.home,'bili','fixture',job,receipt))
        path = wr._path(self.home,'bili')
        path.write_text('{"'+self.key+'":1,"'+self.key+'":2}')
        self.assertEqual(wr.lookup(self.home,'bili',self.key,time.time()),'not_verified')
        path.unlink()
        path.symlink_to('/dev/zero')
        self.assertEqual(wr.lookup(self.home,'bili',self.key,time.time()),'not_verified')

    def worker(self, runtime, send):
        sent = threading.Event()
        calls = []
        def callback(action, **kwargs):
            calls.append(action)
            ret = runtime(action, **kwargs)
            if action['action']=='channel_send_result':
                sent.set()
            return ret
        with patch.object(common,'runtime_command',side_effect=callback), patch.object(common,'home',return_value=self.home):
            common.run_channel_worker('qq','fixture',send=send,receive=lambda: sent.wait(.5),poll_interval=.005)
        self.assertTrue(sent.is_set())
        self.assertEqual(sum(a['action']=='channel_send_result' for a in calls),1)
        return [a for a in calls if a['action']=='channel_send_result'][0]

    def test_real_router_pending_entry_disappears_but_evidence_survives(self):
        manifest = self.home/'plugins/external/qq/plugin.json'
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes((PROJECT/'plugins/external/qq/plugin.json').read_bytes())
        (manifest.parent/'cli.py').touch()
        cfg.write_agent_record(self.home,{"id":"chat-fixture","kind":"chat","channel":"qq","account":"fixture"})
        router = Router(self.home)
        self.addCleanup(router.close)
        wanted, receipt = self.case('qq')
        queued = router.send({'source':wanted['source'],'target':wanted['target'],'message':wanted['message'],'description':'isolated send'},caller=wanted['source'])
        key = queued['id']
        oldest = time.time()
        def protocol(args, **_):
            if args['action']=='channel_take_ready':
                return {'job':router.channel_take_ready(args['channel'],args['account'])}
            self.assertEqual(wr.lookup(self.home,'qq',key,oldest),'adapter_reported_platform_acceptance')
            router.channel_send_result(args['job_id'],args['status'],message_id=args['message_id'])
            return {'ok':True}
        self.assertEqual(self.worker(protocol,lambda job: receipt)['job_id'],key)
        state = json.loads((self.home/'runtime/pending-requests.json').read_text())
        self.assertFalse(any(r['id']==key for r in state['requests']))
        self.assertEqual(wr.lookup(self.home,'qq',key,oldest),'adapter_reported_platform_acceptance')

    def test_evidence_io_error_does_not_change_result_or_send_again(self):
        job, receipt = self.case('qq')
        jobs = iter([job])
        attempts = []
        def protocol(args, **_):
            return {'job':next(jobs,None)} if args['action']=='channel_take_ready' else {'ok':True}
        with patch.object(wr,'observe',side_effect=OSError('PRIVATE_PATH')):
            result = self.worker(protocol,lambda job: (attempts.append(job),receipt)[1])
        self.assertEqual(len(attempts),1)
        self.assertEqual((result['status'],result['message_id']),('ok','71932'))
