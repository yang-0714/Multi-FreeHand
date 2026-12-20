import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from multi_freehand.runtime import config as cfg, prompts
from multi_freehand.runtime.router import Router

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'plugins'))
sys.path.insert(0, str(PROJECT / 'plugins/internal/growth'))
from _shared import common, worker_receipts  # noqa: E402
import channel_feedback  # noqa: E402

CID, ACCOUNT, PEER = 'chat-lark-synthetic', 'fixture', 'oc_PRIVATE_CHAT'
AGENT, SOURCE = 'agent:' + CID, f'channel:lark:{ACCOUNT}:{PEER}'
ORIG, NATIVE, SENDER = 'delivery-original', 'om_PRIVATE_OUTPUT', 'ou_PRIVATE_USER'


class LarkFeedbackProtocol(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.plugin = self.home / 'plugins/internal/growth'
        for place in ('plugins/internal/growth', 'plugins/_shared'):
            shutil.copytree(PROJECT / place, self.home / place, ignore=shutil.ignore_patterns('state', '__pycache__'))
        ext = self.home / 'plugins/external/lark'
        ext.mkdir(parents=True)
        shutil.copy2(PROJECT / 'plugins/external/lark/plugin.json', ext / 'plugin.json')
        (ext / 'cli.py').touch()  # discovery only; no network or account power
        self.record = {'id': CID, 'kind': 'chat', 'channel': 'lark', 'account': ACCOUNT}
        cfg.write_agent_record(self.home, self.record)
        self.base = self.home / 'states' / CID
        self.arc = self.base / 'lark/messages.jsonl'
        self.arc.parent.mkdir()
        self.state = self.plugin / 'state/state.json'
        self.router = Router(self.home)
        self.addCleanup(self.router.close)
        self.reply_args = {'source': AGENT, 'target': SOURCE, 'description': 'fixture',
                           'message': {'text': 'PRIVATE_REPLY'}}
        self.event_at = time.time() - 5
        self.add_turn(ORIG, 1, self.event_at)
        self.job = self.router.send(self.reply_args, caller=AGENT)['id']
        reported = threading.Event()
        def runtime(args, **_):
            if args['action'] == 'channel_take_ready':
                return {'job': self.router.channel_take_ready('lark', ACCOUNT)}
            self.assertEqual(args['job_id'], self.job)
            self.assertEqual(self.router.channel_send_result(args['job_id'], args['status'],
                                    message_id=args['message_id'])['stage'], 'removed')
            reported.set()
            return {'ok': True}
        def adapter(job):
            return {'account': ACCOUNT, 'target': PEER, 'text': job['message']['text'], 'operation': 'send', 'sent': True,
                    'messageId': NATIVE, 'result': {'code': 0, 'data': {'message_id': NATIVE, 'chat_id': PEER}}}
        with patch.object(common, 'runtime_command', side_effect=runtime), patch.object(common, 'home', return_value=self.home):
            common.run_channel_worker('lark', ACCOUNT, lambda: reported.wait(1), adapter)
        self.assertTrue(reported.is_set())
        # Seed a previously reviewed change: the original change verifier has its own real-Router tests.
        common.write_json(self.state, {'channelReplyChanges': {f'{CID}:lark:{ACCOUNT}': {ORIG: {
            'jobId': self.job, 'workerTurn': 1, 'status': 'reviewed_reply_change', 'feedback': 'unknown',
            'deliveryKey': ORIG, 'revision': 'f' * 64, 'platform': 'not_verified', 'evidence': 'router_queue_accepted',
        }}}})
        self.linkspace = ext / 'state/worker-lark-reply-link-v1.json'
        self.assertNotIn('PRIVATE', self.linkspace.read_text())
        self.assertEqual(list(json.loads(self.linkspace.read_text())), [self.job])
        self.clock = json.loads(self.linkspace.read_text())[self.job][0] / 1000
        self.turn = 1

    def event(self, kind, turn, at, **fields):
        cfg.append_jsonl(cfg.events_path(self.home, CID), {'kind': kind, 'agent': AGENT, 'ts': at, 'turn': turn, **fields})

    def add_turn(self, key, turn, at, *, parent=None, peer=PEER, sender=SENDER, actor='user', mixed=False,
                 flat=False, duplicate=False, native=None):
        mid = native or f'om_PRIVATE_EVENT_{turn}'
        msg = {'chat_id': peer, 'chat_type': 'p2p', 'message_id': mid, 'message_type': 'text',
               'content': json.dumps({'text': 'PRIVATE_REMARK'})}
        if parent is not None:
            msg['parent_id'] = parent
        if flat:
            raw = {'type': 'im.message.receive_v1', **msg, 'sender_id': sender}
        else:
            raw = {'header': {'event_type': 'im.message.receive_v1'}, 'event': {'message': msg,
                   'sender': {'sender_id': {'open_id': sender}, 'sender_type': actor}}}
        arr = {'raw': raw, 'at': int(at * 1000), 'sender': sender, 'account': ACCOUNT,
               'peer': peer, 'scope': 'p2p', 'delivery': 'queue', 'id': mid}
        cfg.append_jsonl(self.arc, arr)
        if duplicate:
            cfg.append_jsonl(self.arc, {**arr, 'at': arr['at'] + 10_000})
        self.event('turn_start', turn, at + .02, inputs=[{'message': raw, 'id': key,
                   'source': f'channel:lark:{ACCOUNT}:{peer}', 'created_at': at + .01}]
                   + ([{'id': 'mixed', 'source': 'plugin:router'}] if mixed else []))
        self.event('turn_end', turn, at + .03, status='replied')

    def feedback(self, key, *, lag=.5, **kwargs):
        self.turn += 1
        at = self.clock + lag
        self.add_turn(key, self.turn, at, **kwargs)

    def work(self, lag=12, source='plugin:router'):
        self.turn += 1
        self.event('turn_start', self.turn, self.clock + lag, inputs=[{'id': 'current', 'source': source}])
        cfg.running_path(self.home, CID).write_text(json.dumps({'turn': self.turn}))

    def tool(self, op='channel_feedback_candidate', args=None, error=None):
        p = subprocess.run([sys.executable, str(self.plugin / 'cli.py'), op, json.dumps(args or {})],
                           env={**os.environ, 'MULTI_FREEHAND_HOME': str(self.home), 'MULTI_FREEHAND_AGENT': AGENT},
                           capture_output=True, text=True, timeout=5)
        self.assertNotIn('PRIVATE', p.stdout + p.stderr)
        if error is not None:
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(error, p.stderr)
            return
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def classify(self, loc, outcome, **kwargs):
        return self.tool('review_channel_feedback', {'deliveryKey': ORIG, 'feedbackDeliveryKey': loc,
                                                     'outcome': outcome}, **kwargs)

    def test_native_reference_ignores_malformed_archive_rows(self):
        raw = {'header': {'event_type': 'im.message.receive_v1'}, 'event': {
            'message': {'chat_id': PEER, 'chat_type': 'p2p', 'message_id': NATIVE,
                        'parent_id': 'om_PRIVATE_PARENT', 'message_type': 'text',
                        'content': json.dumps({'text': 'PRIVATE_REMARK'})},
            'sender': {'sender_id': {'open_id': SENDER}, 'sender_type': 'user'}}}
        valid = {'raw': raw, 'sender': SENDER, 'peer': PEER, 'id': NATIVE}
        self.assertEqual(channel_feedback.native_reference(valid), 'om_PRIVATE_PARENT')
        malformed = [None, [], {}, {'raw': raw},
                      {'raw': raw, 'sender': SENDER, 'peer': PEER},
                      {'raw': raw, 'sender': SENDER, 'peer': PEER, 'id': None},
                      {'raw': raw, 'sender': [], 'peer': PEER, 'id': NATIVE}]
        for row in malformed:
            with self.subTest(row=row):
                self.assertIsNone(channel_feedback.native_reference(row))

    def test_real_worker_parent_links_to_candidate_then_classification(self):
        self.feedback('positive', parent=NATIVE)
        self.work()
        before = self.state.read_bytes()
        cue = prompts.turn_prefix(self.home, self.record)
        self.assertIn('待复核的一条飞书原生引用', cue)
        self.assertIn('"feedbackDeliveryKey": "positive"', cue)
        self.assertNotIn('PRIVATE', cue)
        self.assertEqual(self.tool()['link'], 'verified_native_parent')
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(self.classify('positive', 'positive')['feedback'], 'positive')
        self.assertEqual(self.classify('positive', 'positive')['feedback'], 'positive')
        self.classify('positive', 'negative', error='different review')
        self.assertEqual(self.tool()['status'], 'no_reference_verified_in_retained_window')
        info = self.tool('channel_reply_change_report', {'deliveryKey': ORIG})
        self.assertEqual(info['platform'], 'not_verified')
        self.assertEqual(info['evidence'], 'router_queue_accepted')
        self.assertEqual(info['revision'], 'f' * 64)

    def test_follow_up_skip_is_not_a_rating_and_explicit_signals_can_mix(self):
        self.feedback('question', parent=NATIVE)
        self.feedback('negative', lag=1, parent=NATIVE)
        self.feedback('positive', lag=2, parent=NATIVE)
        self.work()
        self.assertEqual(self.classify('positive','positive')['feedback'], 'positive')
        self.assertEqual(self.classify('negative','negative')['feedback'], 'mixed')
        self.assertEqual(self.classify('question','skip')['status'], 'skipped')
        self.assertEqual(self.tool()['status'], 'no_reference_verified_in_retained_window')
        self.assertNotIn('待复核的一条飞书原生引用', prompts.turn_prefix(self.home, self.record))

    def test_reject_wrong_sender_room_parent_replay_not_yet_closed_and_flat_unverified_schema(self):
        bad = [{'sender':'ou_other'}, {'peer':'oc_other'}, {'parent':'om_OTHER_NATIVE'}, {'parent':None},
               {'duplicate':True}, {'mixed':True}, {'flat':True}, {'actor':'app'}, {'lag':-.2}, {'lag':13}]
        for i, extra in enumerate(bad):
            self.feedback(f'noise-{i}', **{'lag':.5+i/4,'parent':NATIVE,**extra})
        self.work()
        self.assertEqual(self.tool()['status'], 'no_reference_verified_in_retained_window')
        self.classify('noise-0','positive',error='currently identified')

    def test_ordinary_user_turn_and_absent_native_link_do_not_project_or_write(self):
        self.feedback('reply', parent=NATIVE)
        self.work(source=SOURCE)
        self.tool(error='Feishu Router work turn')
        self.assertNotIn('待复核的一条飞书原生引用', prompts.turn_prefix(self.home, self.record))
        self.linkspace.unlink()
        self.work()
        self.assertEqual(self.tool()['status'], 'no_reference_verified_in_retained_window')

    def test_conflicting_native_number_for_same_job_disables_the_association(self):
        job = {'id': self.job, 'channel': 'lark', 'account': ACCOUNT, 'source': AGENT, 'target': SOURCE,
               'peer': PEER, 'message': {'text': 'PRIVATE_REPLY'}}
        alternative = 'om_PRIVATE_SECOND'
        self.assertTrue(worker_receipts.observe(self.home, 'lark', ACCOUNT, job, {'account': ACCOUNT, 'target': PEER,
            'text': 'PRIVATE_REPLY', 'operation': 'send', 'sent': True, 'messageId': alternative,
            'result': {'data': {'message_id': alternative}}}))
        self.feedback('first', parent=NATIVE)
        self.feedback('second', lag=1, parent=alternative)
        self.work()
        self.assertEqual(self.tool()['status'], 'no_reference_verified_in_retained_window')
        self.assertEqual(worker_receipts.lookup(self.home, 'lark', self.job, self.clock-.01),
                         'adapter_reported_platform_acceptance')
