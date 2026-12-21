import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / 'plugins/internal/memory/cli.py'


class MemoryReviewTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.env = {**os.environ, 'MULTI_FREEHAND_HOME': home.name,
                    'MULTI_FREEHAND_AGENT': 'agent:chat-owner'}

    def cli(self, op, args=None, *, agent='chat-owner', error=None):
        env = {**self.env, 'MULTI_FREEHAND_AGENT': 'agent:' + agent}
        command = [sys.executable, str(CLI), op]
        data = None
        if op == 'events':
            data = json.dumps({'agent': {'id': agent}})
        else:
            command.append(json.dumps(args))
        result = subprocess.run(command, input=data, capture_output=True, text=True,
                                env=env, timeout=5, check=False)
        if error is not None:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def add(self, kind, **more):
        return self.cli('add', {'kind': kind, 'text': kind + ' evidence', **more})['memoryId']

    def current(self, agent='chat-owner'):
        return self.cli('find', {'kind': 'experience', 'currentOnly': True}, agent=agent)

    def test_only_unreviewed_evidence_is_not_current(self):
        memory = self.add('experience', scope='global')
        self.assertEqual(self.current(), [])
        self.assertEqual(self.cli('get', {'memoryId': memory})['status'], 'draft')
        self.assertEqual(self.cli('find', {'kind': 'experience'})[0]['memoryId'], memory)
        state = Path(self.env['MULTI_FREEHAND_HOME']) / 'plugins/internal/memory/state/state.json'
        old = json.loads(state.read_text())
        old['memories'][0].pop('status')
        state.write_text(json.dumps(old))
        self.assertEqual(self.current(), [])

    def test_review_changes_current_visibility_without_hiding_lookup(self):
        import time
        due = self.add('promise', dueAt=int(time.time() * 1000) - 60000)
        event = self.add('event', scope='global')
        memory = self.add('experience')
        self.add('experience', status='invalidated', scope='global')
        def ids(agent='chat-owner'):
            return [m['memoryId'] for m in self.current(agent)]
        self.assertEqual(ids(), [])
        self.cli('review', {'memoryId': memory, 'action': 'promote',
                            'promoteCriteria': 'fixture', 'evidence': [event]})
        self.assertEqual(ids(), [memory])
        self.assertEqual(ids('chat-other'), [])
        self.cli('review', {'memoryId': memory, 'action': 'reject', 'rejectReason': 'fixture'})
        self.assertEqual(ids(), [])
        self.assertEqual(self.cli('get', {'memoryId': memory})['status'], 'invalidated')

    def test_open_promise_lookup_excludes_resolved_before_scoring_and_pagination(self):
        active = self.add('promise', text='release', scope='global')
        private = self.add('promise', text='release local')
        done = self.add('promise', text='release release release')
        cancelled = self.add('promise', text='release cancelled')
        self.cli('resolve', {'memoryId': done})
        self.cli('resolve', {'memoryId': cancelled, 'outcome': 'cancelled'})
        self.cli('add', {'kind': 'promise', 'text': 'release other line'}, agent='chat-other')
        self.add('event', text='release event')
        state = Path(self.env['MULTI_FREEHAND_HOME']) / 'plugins/internal/memory/state/state.json'
        before = state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns
        args = {'kind': 'promise', 'openOnly': True, 'query': 'release'}
        query = lambda args, **kw: [r['memoryId'] for r in self.cli('find', args, **kw)]
        self.assertEqual(set(query(args)), {active, private})
        first = query({**args, 'limit': 1})
        second = query({**args, 'limit': 1, 'offset': 1})
        self.assertEqual(len(first + second), 2)
        self.assertEqual(set(first + second), {active, private})
        self.assertEqual(query({**args, 'scope': 'line'}), [private])
        self.assertEqual(query(args, agent='chat-unrelated'), [active])
        self.assertEqual(set(query({**args, 'openOnly': False})), {active, private, done, cancelled})
        self.assertEqual(self.cli('get', {'memoryId': done})['outcome'], 'done')
        self.assertEqual(before, (state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns))

    def test_resolve_retry_preserves_first_outcome_and_timestamp(self):
        promise = self.add('promise')
        params = {'memoryId': promise}
        cancelled = self.cli('resolve', {**params, 'outcome': 'cancelled'})
        before = (Path(self.env['MULTI_FREEHAND_HOME']) /
                  'plugins/internal/memory/state/state.json').read_bytes()
        self.cli('resolve', params, error='already resolved as cancelled')
        self.cli('resolve', {**params, 'outcome': 'done'}, error='already resolved as cancelled')
        self.assertEqual(self.cli('resolve', {**params, 'outcome': 'cancelled'}), cancelled)
        self.assertEqual(self.cli('get', params), cancelled)
        self.assertFalse(self.cli('find', {'kind': 'promise', 'openOnly': True}))
        self.assertEqual(before, (Path(self.env['MULTI_FREEHAND_HOME']) /
                                  'plugins/internal/memory/state/state.json').read_bytes())
        new = {'memoryId': self.add('promise')}
        for invalid in (None, '', False):
            self.cli('resolve', {**new, 'outcome': invalid}, error='Invalid outcome')
        self.assertEqual(self.cli('find', {'kind': 'promise', 'openOnly': True})[0]['memoryId'], new['memoryId'])
        done = self.cli('resolve', new)
        self.assertEqual(done['outcome'], 'done')
        self.assertEqual(self.cli('resolve', {**new, 'outcome': 'done'}), done)
        self.cli('resolve', {**new, 'outcome': 'cancelled'}, error='already resolved as done')

    def test_open_promise_lookup_validates_flag_and_kind(self):
        for args in ({'openOnly': True}, {'kind': 'event', 'openOnly': True},
                     {'kind': 'experience', 'openOnly': True, 'currentOnly': True}):
            self.cli('find', args, error='requires kind=promise')
        for flag in ('true', 1, None):
            self.cli('find', {'kind': 'promise', 'openOnly': flag}, error='openOnly must be a boolean')

    def test_current_experience_search_filters_before_ranking_and_preserves_history(self):
        source = self.add('event', scope='global')
        private = self.add('event')
        first = self.add('experience', scope='global', text='alpha beta')
        second = self.add('experience', text='alpha beta')
        draft = self.add('experience', scope='global', text='alpha beta alpha beta alpha beta')
        rejected = self.add('experience', scope='global', status='invalidated', text='alpha beta alpha')
        for lesson, evidence in ((first, source), (second, private)):
            self.cli('review', {'memoryId': lesson, 'action': 'promote',
                                'promoteCriteria': 'fixture', 'evidence': [evidence]})
        state = Path(self.env['MULTI_FREEHAND_HOME']) / 'plugins/internal/memory/state/state.json'
        before = state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns
        args = {'kind': 'experience', 'query': 'alpha beta'}
        def ids(args, **more):
            return [m['memoryId'] for m in self.cli('find', args, **more)]
        current = {**args, 'currentOnly': True}
        self.assertEqual(set(ids(args)), {first, second, draft, rejected})
        self.assertEqual(set(ids({**args, 'currentOnly': False})), {first, second, draft, rejected})
        self.assertEqual(ids({**current, 'limit': 1}), ids(current)[:1])
        self.assertEqual(ids({**current, 'offset': 1}), ids(current)[1:])
        self.assertEqual(set(ids(current)), {first, second})
        self.assertEqual(ids({**current, 'scope': 'line'}), [second])
        self.assertEqual(ids(current, agent='chat-other'), [first])
        self.assertEqual(before, (state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns))
        raw = json.loads(state.read_text())
        next(m for m in raw['memories'] if m['memoryId'] == source)['learnedAt'] = 0
        state.write_text(json.dumps(raw))
        before = state.read_bytes()
        self.assertEqual(ids(current), [second])
        self.assertEqual(ids(current, agent='chat-other'), [])
        self.assertEqual(before, state.read_bytes())
        self.assertEqual(self.cli('get', {'memoryId': first})['status'], 'verified')
        self.cli('forget', {'memoryId': private})
        self.assertEqual(ids(current), [])
        self.assertEqual(set(ids(args)), {first, second, draft, rejected})

    def test_current_experience_search_validates_flag_and_kind(self):
        self.cli('find', {'currentOnly': True}, error='kind=experience')
        self.cli('find', {'kind': 'event', 'currentOnly': True}, error='kind=experience')
        for flag in ('true', 1, None, []):
            with self.subTest(flag=flag):
                self.cli('find', {'kind': 'experience', 'currentOnly': flag}, error='must be a boolean')

    def test_current_lookup_by_id_rechecks_evidence_and_keeps_history_read_only(self):
        source = self.add('event', scope='global')
        boundary = 'Only for the documented context. ' * 20
        lesson = self.add('experience', boundary=boundary.strip())
        args = {'memoryId': lesson, 'currentOnly': True}
        self.cli('get', args, error='current experience')
        self.cli('get', {'memoryId': source, 'currentOnly': True}, error='current experience')
        self.cli('get', {**args, 'currentOnly': 'true'}, error='must be a boolean')
        self.cli('review', {'memoryId': lesson, 'action': 'promote',
                            'promoteCriteria': 'fixture', 'evidence': [source]})
        state = Path(self.env['MULTI_FREEHAND_HOME']) / 'plugins/internal/memory/state/state.json'
        raw = json.loads(state.read_text())
        active = self.cli('get', args)
        self.assertEqual(active['boundary'], boundary.strip())
        self.cli('get', args, agent='chat-other', error='not found')
        next(row for row in raw['memories'] if row['memoryId'] == source)['learnedAt'] = 0
        state.write_text(json.dumps(raw))
        before = state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns
        self.cli('get', args, error='current experience')
        self.assertEqual(self.cli('get', {**args, 'currentOnly': False}), active)
        self.assertEqual(before, (state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns))

    def test_events_omit_experience_body_and_current_lookup_preserves_boundary(self):
        source = self.add('event', scope='global', text='source must not leak as an experience field')
        limited = self.add('experience', boundary='Only when  the user asks.\nNot for unsolicited advice.',
                           description='lookup only metadata')
        long_boundary = 'A' * 230 + ' but not for uncertain amounts.'
        longer = self.add('experience', boundary=long_boundary, text='suggest a specific next step')
        for lesson in (limited, longer):
            self.cli('review', {'memoryId': lesson, 'action': 'promote',
                                'promoteCriteria': 'fixture review', 'evidence': [source]})
        batch = self.cli('events')['events']
        self.assertEqual([e['type'] for e in batch[-2:]], ['memory.review', 'memory.review'])
        self.assertNotIn('boundary', json.dumps(batch))
        self.assertNotIn('suggest a specific next step', json.dumps(batch))
        self.assertEqual(self.cli('get', {'memoryId': longer, 'currentOnly': True})['boundary'], long_boundary)
        self.assertEqual(self.current('chat-other'), [])
        self.cli('forget', {'memoryId': source})
        self.assertEqual(self.current(), [])

    def test_review_checks_reference_type_scope_and_expiry(self):
        local = self.add('event')
        other = self.cli('add', {'kind': 'event', 'text': 'other line'}, agent='chat-other')['memoryId']
        public = self.add('world_fact', scope='global')
        expired = self.add('event', scope='global')
        promise = self.add('promise', scope='global')
        derived = self.add('experience', scope='global')
        private_lesson = self.add('experience')
        lesson = self.add('experience', scope='global')
        state = Path(self.env['MULTI_FREEHAND_HOME']) / 'plugins/internal/memory/state/state.json'
        raw = json.loads(state.read_text())
        next(m for m in raw['memories'] if m['memoryId'] == expired)['learnedAt'] = 0
        state.write_text(json.dumps(raw))
        review = {'memoryId': lesson, 'action': 'promote', 'promoteCriteria': 'fixture review'}
        for evidence in ([], ['does-not-exist'], [lesson], [derived], [promise], [local], [other],
                         [expired], [public, 'does-not-exist']):
            with self.subTest(evidence=evidence):
                self.cli('review', {**review, 'evidence': evidence}, error='Evidence')
        self.assertEqual(self.cli('get', {'memoryId': lesson})['status'], 'draft')
        self.cli('review', {**review, 'memoryId': private_lesson, 'evidence': [other]}, error='Evidence')
        self.assertEqual(self.cli('review', {**review, 'memoryId': private_lesson,
                                             'evidence': [local]})['status'], 'verified')
        checked = self.cli('review', {**review, 'evidence': [public, public]})
        self.assertEqual(checked['evidence'], [public])
        self.assertIn(lesson, [m['memoryId'] for m in self.current('chat-other')])

    def test_direct_and_legacy_verification_do_not_bypass_review(self):
        source = self.add('event', scope='global')
        self.cli('add', {'kind': 'experience', 'text': 'direct', 'status': 'verified',
                         'evidence': [source]}, error='review promote')
        lesson = self.add('experience', scope='global')
        state = Path(self.env['MULTI_FREEHAND_HOME']) / 'plugins/internal/memory/state/state.json'
        raw = json.loads(state.read_text())
        old = next(m for m in raw['memories'] if m['memoryId'] == lesson)
        old.update(status='verified', evidence=[source], reviewedAt=100)
        state.write_text(json.dumps(raw))
        def ids():
            return [m['memoryId'] for m in self.current()]
        self.assertNotIn(lesson, ids())
        self.assertEqual(self.cli('get', {'memoryId': lesson})['status'], 'verified')
        old['promoteCriteria'] = 'legacy review with valid sources'
        state.write_text(json.dumps(raw))
        self.assertIn(lesson, ids())
        self.cli('review', {'memoryId': lesson, 'action': 'promote',
                            'promoteCriteria': 'fixture', 'evidence': [source]})
        self.assertIn(lesson, ids())
        current = json.loads(state.read_text())
        aged = json.loads(state.read_text())
        next(m for m in aged['memories'] if m['memoryId'] == source)['learnedAt'] = 0
        state.write_text(json.dumps(aged))
        self.assertNotIn(lesson, ids())
        state.write_text(json.dumps(current))
        self.cli('forget', {'memoryId': source})
        self.assertNotIn(lesson, ids())
        self.assertEqual(self.cli('get', {'memoryId': lesson})['status'], 'verified')


if __name__ == '__main__':
    unittest.main()
