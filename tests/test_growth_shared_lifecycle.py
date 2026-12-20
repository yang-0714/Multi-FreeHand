"""Memory publishing through real prompt hooks to Growth's native request verifier."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from multi_freehand.runtime import config as cfg, messages, prompts
from multi_freehand.runtime.calltrace import Trace


PROJECT = Path(__file__).resolve().parents[1]
LOCAL = 'chat-local-default'
CHANNELS = ('bili', 'github', 'lark', 'qq', 'tieba')
HEADING = '## 跨渠道工作检查（只在匹配场景使用，当前请求优先）'
HEADER = '[harness] turn prefix (rebuilt at the start of each turn and folded when the turn ends)'


class SharedLifecycleTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        for name in ('_shared', 'internal/memory', 'internal/growth'):
            shutil.copytree(PROJECT / 'plugins' / name, self.home / 'plugins' / name,
                            ignore=shutil.ignore_patterns('__pycache__', 'state'))
        self.memory_path = self.home / 'plugins/internal/memory/state/state.json'
        self.records = [dict(id=LOCAL, kind='chat', channel='local', account='default')]
        self.records += [dict(id=f'chat-{name}-fixture', kind='chat', channel=name, account='fixture')
                         for name in CHANNELS]
        for record in self.records:
            cfg.write_agent_record(self.home, record)
        self.source_id = self.memory('add', kind='event', scope='global', text='RAW_SOURCE_CANARY')['memoryId']
        self.lesson_id = self.memory('add', kind='experience', scope='global',
                                     text='RAW_LESSON_CANARY', boundary='FIXTURE_BOUNDARY')['memoryId']
        self.memory('review', memoryId=self.lesson_id, action='promote',
                    promoteCriteria='FIXTURE_REVIEW', evidence=[self.source_id])
        self.first_revision = self.publish('FIRST_ACTION_CANARY')['revision']

    def cli(self, plugin, op, args, agent=LOCAL, *, error=None):
        command = [sys.executable, str(self.home / f'plugins/internal/{plugin}/cli.py'), op]
        if args is not None:
            command.append(json.dumps(args))
        result = subprocess.run(command, input='', env={**os.environ, 'MULTI_FREEHAND_HOME': str(self.home),
                                'MULTI_FREEHAND_AGENT': 'agent:' + agent},
                                capture_output=True, text=True, timeout=10)
        if error is not None:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return None
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def memory(self, op, **args):
        return self.cli('memory', op, args)

    def publish(self, action):
        self.memory('share_practice', memoryId=self.lesson_id, action='publish',
                    practice={'when': 'FIXTURE_CONDITION', 'action': action, 'check': 'FIXTURE_CHECK'})
        return self.cli('memory', 'shared_current', None)

    def rendered(self, record):
        text = prompts.turn_prefix(self.home, record)
        self.assertNotIn('RAW_SOURCE_CANARY', text)
        self.assertNotIn('RAW_LESSON_CANARY', text)
        return text

    def request(self, record, turn, *, stale_attachment=None, edit_prefix=None):
        """Record a synthetic model call with a prefix from the real contribution hook."""
        agent = record['id']
        address = 'agent:' + agent
        event_path = cfg.events_path(self.home, agent)
        base = event_path.parent
        journal = base / 'session/log/journal.jsonl'
        journal.parent.mkdir(parents=True, exist_ok=True)
        trace = Trace(base / 'trace')
        row = {'source': 'plugin:router', 'id': f'wake-{turn}', 'message': {'text': 'WORK_INPUT_CANARY'}}
        if stale_attachment is not None:
            row['attachment'] = {'oldPublication': stale_attachment}
        cfg.append_jsonl(event_path, {'kind': 'turn_start', 'agent': address, 'turn': turn,
                                     'ts': time.time() - .001, 'inputs': [row]})
        cfg.running_path(self.home, agent).write_text(json.dumps({'turn': turn}))
        body = self.rendered(record)
        if edit_prefix is not None:
            body = edit_prefix(body)
        prefix = {'role': 'developer', 'content': HEADER + '\n\n' + body}
        inbound = {'role': 'user', 'content': messages.render_delivery_text({**row, 'target': address})}
        n = trace.request({'input': [prefix, inbound]}, 'input', turn, step=turn, inputs=[inbound])
        trace.response(n, True, status='completed', output=[])
        response = json.loads(trace.requests.read_text().splitlines()[-1])
        cfg.append_jsonl(journal, {'kind': 'model_call', 'turn': turn, 'request': n,
                                  'ts': response['ts'], 'status': 'completed'})
        return n

    def end(self, record, turn):
        agent = record['id']
        cfg.append_jsonl(cfg.events_path(self.home, agent),
                         {'kind': 'turn_end', 'agent': 'agent:' + agent, 'turn': turn, 'status': 'replied'})

    def verify(self, record):
        result = self.cli('growth', 'verify_shared_read', {}, record['id'])
        self.assertNotIn('CANARY', json.dumps(result))
        return result

    def test_prefix_must_carry_complete_current_practice_not_just_its_version(self):
        def marker_only(text):
            return '\n\n'.join('\n'.join((section.splitlines()[0], section.splitlines()[-1]))
                              if section.startswith(HEADING + '\n') else section
                              for section in text.split('\n\n'))

        peer = self.records[-1]
        cases = (
            (marker_only, 'current_version_not_verified_in_prefix'),
            (lambda text: text.replace('FIRST_ACTION_CANARY', 'WRONG_ACTION_CANARY'),
             'current_version_not_verified_in_prefix'),
            (lambda text: text.replace('FIXTURE_BOUNDARY', 'WRONG_BOUNDARY_CANARY'),
             'current_version_not_verified_in_prefix'),
            (lambda text: text+'\n\n'+next(s for s in text.split('\n\n')
                                           if s.startswith(HEADING+'\n')),
             'current_version_not_verified_in_prefix'),
            (lambda text: text, 'verified_in_first_request'),
        )
        for n, (edit, expected) in enumerate(cases, 40):
            with self.subTest(n=n):
                self.request(peer, n, edit_prefix=edit)
                res = self.verify(peer)
                self.end(peer, n)
                self.assertEqual(res['status'], expected)
                self.assertEqual(res['revision'], self.first_revision)
                self.assertNotIn('sectionSha256', res)

    def test_publish_replace_and_withdraw_on_six_new_prefixes(self):
        old = {r['id']: next(p for p in self.rendered(r).split('\n\n') if p.startswith(HEADING + '\n'))
               for r in self.records}
        for text in old.values():
            self.assertIn('FIRST_ACTION_CANARY', text)
            self.assertIn(self.first_revision, text)
        peer = self.records[1]
        # Publish after the first request: the previous native request cannot
        # verify the newly current revision, even if its own revision was valid.
        original = self.request(peer, 21)
        read = self.verify(peer)
        self.assertEqual((read['status'], read['revision'], read['request']),
                         ('verified_in_first_request', self.first_revision, original))
        new = self.publish('SECOND_ACTION_CANARY')['revision']
        self.assertNotEqual(new, self.first_revision)
        stale = self.verify(peer)
        self.assertEqual((stale['status'], stale['revision'], stale['request']),
                         ('current_version_not_verified_in_prefix', new, original))
        self.end(peer, 21)
        for record in self.records:
            with self.subTest(channel=record['channel']):
                actual = self.rendered(record)
                self.assertIn(new, actual)
                self.assertIn('SECOND_ACTION_CANARY', actual)
                self.assertNotIn(self.first_revision, actual)
                self.assertNotIn('FIRST_ACTION_CANARY', actual)
                n = self.request(record, 22, stale_attachment=old[record['id']])
                current = self.verify(record)
                self.assertEqual((current['status'], current['revision'], current['request']),
                                 ('verified_in_first_request', new, n))
                self.end(record, 22)
        self.assertTrue(self.memory('share_practice', memoryId=self.lesson_id, action='withdraw')['withdrawn'])
        for record in self.records:
            with self.subTest(withdrawn=record['channel']):
                self.assertNotIn(HEADING, self.rendered(record))
                self.request(record, 23, stale_attachment=old[record['id']])
                self.assertEqual(self.verify(record), {'status': 'current_practice_unavailable'})
        self.assertEqual(self.memory('get', memoryId=self.lesson_id)['status'], 'verified')

    def test_identical_republication_does_not_revive_old_request_or_watch(self):
        local = self.records[0]
        # Identical retries while the same publication is current stay idempotent.
        self.assertEqual(self.publish('FIRST_ACTION_CANARY')['revision'], self.first_revision)
        old_request = self.request(local, 31)
        watch = self.cli('growth', 'arm_adoption', {'memoryId': self.lesson_id})
        self.assertEqual(watch['revision'], self.first_revision)
        self.assertEqual(self.verify(local)['status'], 'verified_in_first_request')

        self.assertTrue(self.memory('share_practice', memoryId=self.lesson_id, action='withdraw')['withdrawn'])
        self.assertEqual(self.verify(local), {'status': 'current_practice_unavailable'})
        self.assertEqual(self.cli('growth', 'adoption_status', {})['status'], 'practice_unavailable')
        republished = self.publish('FIRST_ACTION_CANARY')['revision']
        self.assertNotEqual(republished, self.first_revision)
        self.assertEqual(self.publish('FIRST_ACTION_CANARY')['revision'], republished)
        previous = self.verify(local)
        self.assertEqual((previous['status'], previous['revision'], previous['request']),
                         ('current_version_not_verified_in_prefix', republished, old_request))
        self.assertEqual(self.cli('growth', 'adoption_status', {})['status'], 'practice_changed')
        self.end(local, 31)
        current_request = self.request(local, 32)
        current = self.verify(local)
        self.assertEqual((current['status'], current['revision'], current['request']),
                         ('verified_in_first_request', republished, current_request))

    def test_legacy_publication_keeps_revision_until_a_new_publication(self):
        state = json.loads(self.memory_path.read_text())
        # Emulate a publication from before generation IDs were recorded.
        state['sharedPractice'].pop('publicationId', None)
        self.memory_path.write_text(json.dumps(state))
        legacy = self.cli('memory', 'shared_current', None)
        old_shape = {'memoryId': self.lesson_id, 'reviewedAt': state['sharedPractice']['reviewedAt'],
                     'boundary': 'FIXTURE_BOUNDARY', 'evidence': [self.source_id],
                     'practice': state['sharedPractice']['practice']}
        old_hash = hashlib.sha256(json.dumps(old_shape, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(legacy, {'memoryId': self.lesson_id, 'revision': old_hash})
        self.assertEqual(self.publish('FIRST_ACTION_CANARY'), legacy)
        self.assertNotIn('publicationId', json.loads(self.memory_path.read_text())['sharedPractice'])
        replacement = self.publish('SECOND_ACTION_CANARY')
        self.assertNotEqual(replacement, legacy)
        self.assertIn('publicationId', json.loads(self.memory_path.read_text())['sharedPractice'])

    def test_source_expiry_stops_projection_without_rewriting_history(self):
        # Age only the synthetic source; run the actual read path and TTL policy.
        state = json.loads(self.memory_path.read_text())
        source = next(r for r in state['memories'] if r['memoryId'] == self.source_id)
        source['learnedAt'] = int(time.time() * 1000) - 8 * 86400000
        self.memory_path.write_text(json.dumps(state))
        before = self.memory_path.read_bytes()
        for record in self.records:
            self.assertNotIn(HEADING, self.rendered(record))
        peer = self.records[-1]
        self.request(peer, 24, stale_attachment={'revision': self.first_revision, 'text': 'FIRST_ACTION_CANARY'})
        self.assertEqual(self.verify(peer), {'status': 'current_practice_unavailable'})
        self.assertEqual(self.memory('get', memoryId=self.lesson_id)['status'], 'verified')
        self.cli('memory', 'get', {'memoryId': self.lesson_id, 'currentOnly': True},
                 error='not a current experience with available evidence')
        self.assertEqual(self.memory_path.read_bytes(), before)
