import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / 'plugins/internal/social/cli.py'


class SocialLoopRoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def call(self, op, args=None, *, agent=None, error=None):
        env = {**os.environ, 'MULTI_FREEHAND_HOME': str(self.home), 'MULTI_FREEHAND_AGENT': 'agent:fixture'}
        command = [sys.executable, str(CLI), op]
        if op != 'events':
            command.append(json.dumps(args))
        proc = subprocess.run(command, input=json.dumps({'agent': agent}) if agent else '',
                              env=env, text=True, capture_output=True, timeout=5)
        if error:
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(error, proc.stderr)
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    @staticmethod
    def identity(channel, account, peer):
        return {'channel': channel, 'account': account, 'externalUserId': peer}

    def events(self, channel, account, kind='chat'):
        return self.call('events', agent={'id': 'fixture', 'kind': kind, 'channel': channel, 'account': account})['events']

    def open_loops(self, person, identity):
        return [row for row in self.call('profile', {'personId': person})['loops']
                if row['status'] == 'open' and row.get('identity') == identity]

    def test_routes_survive_merge_and_do_not_follow_other_accounts(self):
        qq = self.identity('qq', 'home', 'peer1')
        lark = self.identity('lark', 'work', 'peer2')
        p1 = self.call('upsert', {**qq, 'displayName': 'same'})
        p2 = self.call('upsert', {**lark, 'displayName': 'same'})
        self.assertNotEqual(p1['personId'], p2['personId'])
        record = lambda p, **kv: self.call('record', {'personId': p['personId'], **kv})
        loop1 = record(p1, openLoop='first')['loops'][0]['loopId']
        loop2 = record(p2, openLoop='second')['loops'][0]['loopId']
        # Simulate the old state shape, before records carried explicit routes.
        state = self.home / 'plugins/internal/social/state/state.json'
        data = json.loads(state.read_text())
        for p in data['people'].values():
            p['loops'][0].pop('identity')
        state.write_text(json.dumps(data))
        self.call('link', {'personId': p1['personId'], 'otherPersonId': p2['personId']})
        for identity, loop in [(qq, loop1), (lark, loop2)]:
            items = self.open_loops(p1['personId'], identity)
            self.assertEqual([entry['loopId'] for entry in items], [loop])
            self.assertEqual(items[0]['identity']['externalUserId'], identity['externalUserId'])
        self.assertEqual(self.events('qq', 'other'), [])
        self.assertEqual(self.events('qq', 'home', 'task'), [])
        self.assertEqual(self.call('events')['events'], [])
        self.call('record', {'personId': p1['personId'], 'openLoop': 'ambiguous'}, error='specify loopIdentity')
        self.call('record', {'personId': p1['personId'], 'openLoop': 'wrong', 'loopIdentity': {**qq, 'externalUserId': 'unknown'}},
                  error='known identity')
        for route in [lark, qq, lark]:
            record(p1, openLoop='same text', loopIdentity=route)
        profile = self.call('profile', {'personId': p1['personId']})
        self.assertEqual(len(profile['loops']), 4)
        record(p1, closeLoopId=loop2)
        self.assertEqual([e['text'] for e in self.open_loops(p1['personId'], lark)], ['same text'])
        self.assertEqual(self.events('lark', 'work')[-1]['type'], 'social.loop_closed')

    def test_delayed_retry_does_not_reopen_a_closed_followup(self):
        lark = self.identity('lark', 'work', 'peer2')
        p = self.call('upsert', lark)
        pid = {'personId': p['personId']}
        args = {**pid, 'openLoop': 'send status', 'loopRef': 'lark:message-1'}
        first = self.call('record', args)['loops'][0]
        repeated = self.call('record', args)['loops']
        self.assertEqual(repeated, [first])
        self.call('record', {**pid, 'closeLoopId': first['loopId']})
        state = self.home / 'plugins/internal/social/state/state.json'
        before = state.read_bytes()
        retry = self.call('record', args)['loops']
        self.assertEqual(len(retry), 1)
        self.assertEqual(retry[0]['status'], 'closed')
        self.assertEqual(self.open_loops(p['personId'], lark), [])
        self.assertEqual(state.read_bytes(), before)
        self.call('record', {**args, 'openLoop': 'unrelated task'}, error='different openLoop')
        self.assertEqual(state.read_bytes(), before)
        new = self.call('record', {**args, 'loopRef': 'lark:message-2'})['loops'][1]
        self.assertNotEqual(first['loopId'], new['loopId'])
        self.assertEqual([row['loopId'] for row in self.open_loops(p['personId'], lark)], [new['loopId']])
        self.assertNotIn('loopRef', self.events('lark', 'work')[-1])

    def test_reference_is_scoped_to_identity_even_after_merge(self):
        qq = self.identity('qq', 'home', 'peer1')
        lark = self.identity('lark', 'work', 'peer2')
        p1, p2 = self.call('upsert', qq), self.call('upsert', lark)
        payload = {'openLoop': 'check back', 'loopRef': 'message-1'}
        q = self.call('record', {'personId': p1['personId'], **payload})['loops'][0]
        l = self.call('record', {'personId': p2['personId'], **payload})['loops'][0]
        self.call('link', {'personId': p1['personId'], 'otherPersonId': p2['personId']})
        self.call('record', {'personId': p1['personId'], 'closeLoopId': l['loopId']})
        result = self.call('record', {'personId': p1['personId'], 'loopIdentity': lark, **payload})
        self.assertEqual(len(result['loops']), 2)
        self.assertEqual(self.open_loops(p1['personId'], lark), [])
        self.assertEqual(self.open_loops(p1['personId'], qq)[0]['loopId'], q['loopId'])
        self.call('record', {'personId': p1['personId'], 'loopRef': 'orphan'}, error='requires openLoop')
        self.call('record', {'personId': p1['personId'], 'loopIdentity': lark,
                             **{**payload, 'loopRef': '   '}}, error='non-empty string')

    def test_ambiguous_legacy_loop_is_queryable_but_not_routed(self):
        qq = self.identity('qq', 'home', 'peer1')
        lark = self.identity('lark', 'work', 'peer2')
        p = self.call('upsert', qq)
        self.call('link', {'personId': p['personId'], **lark})
        state = self.home / 'plugins/internal/social/state/state.json'
        data = json.loads(state.read_text())
        data['people'][p['personId']]['loops'].append({'loopId': 'legacy', 'status': 'open', 'text': 'uncertain'})
        state.write_text(json.dumps(data))
        self.assertNotIn('social.loop_opened', [e['type'] for e in self.events('qq', 'home')])
        self.assertNotIn('social.loop_opened', [e['type'] for e in self.events('lark', 'work')])
        self.assertEqual(self.call('profile', {'personId': p['personId']})['loops'][0]['loopId'], 'legacy')


if __name__ == '__main__':
    unittest.main()
