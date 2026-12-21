import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / 'plugins' if (ROOT / 'plugins').exists() else ROOT


class PersonaEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)

    def call(self, plugin, operation, args=None, *, agent='chat-test', error=None):
        command = [sys.executable, str(PLUGINS / 'internal' / plugin / 'cli.py'), operation]
        if args is not None:
            command.append(json.dumps(args))
        result = subprocess.run(command, text=True, capture_output=True, timeout=5,
                                env={**os.environ, 'MULTI_FREEHAND_HOME': str(self.home),
                                     'MULTI_FREEHAND_AGENT': 'agent:' + agent})
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout if operation == 'chat_turn_prefix' else json.loads(result.stdout)

    def setup_rule(self, practice=None):
        def evidence(scope):
            return self.call('memory', 'add', {'kind': 'event', 'scope': scope,
                                               'text': 'source-only: not for prompt'})['memoryId']
        private, public = evidence('line'), evidence('global')
        rule = self.call('persona', 'observe', {'text': 'respond to the shared item', 'why': 'test',
                                                 'source': 'fixture'})['ruleId']
        args = {'ruleId': rule, 'scenario': 'share'}
        self.call('persona', 'attach_evidence', {**args, 'memoryIds': [private]}, error='global observations')
        self.call('persona', 'attach_evidence', {**args, 'memoryIds': ['missing']}, error='global observations')
        self.call('persona', 'attach_evidence', {**args, 'memoryIds': [public, public],
                                                  **({'practice': practice} if practice else {})})
        return rule, public

    def test_selected_trial_feedback_and_retirement(self):
        rule, public = self.setup_rule()
        promote = {'ruleId': rule, 'confirm': True, 'reason': 'test'}
        prefix = lambda **kw: self.call('persona', 'chat_turn_prefix', **kw)
        self.assertNotIn('shared item', prefix())
        self.call('persona', 'promote', promote, error='positive explicit')
        self.call('persona', 'start_trial', promote, agent='chat-other', error='another Chat')
        trial_id = self.call('persona', 'start_trial', promote)['trialId']
        self.assertIn('分享：respond to the shared item', prefix())
        self.assertNotIn('shared item', prefix(agent='chat-other'))
        self.assertNotIn('source-only', prefix())
        self.assertFalse(self.call('persona', 'read', agent='chat-other')['learning'])
        args = {'ruleId': rule, 'reference': 'outbox:example', 'scenario': 'share', 'trialId': trial_id}
        first = self.call('persona', 'applied', args)
        self.assertEqual(first['outcome'], 'unknown')
        self.assertEqual(first, self.call('persona', 'applied', args))
        self.call('persona', 'applied', {**args, 'scenario': 'help'}, error='scenario')
        feedback = {'ruleId': rule, 'applicationId': first['applicationId'], 'note': 'test'}
        self.call('persona', 'feedback', {**feedback, 'outcome': 'positive'}, error='requires a source')
        self.call('persona', 'feedback', {**feedback, 'outcome': 'positive', 'source': 'user:example2'})
        self.call('persona', 'feedback', {**feedback, 'outcome': 'unknown'})
        self.assertEqual(self.call('persona', 'promote', promote)['status'], 'active')
        self.assertIn('shared item', prefix())
        self.assertNotIn('shared item', prefix(agent='chat-other'))
        self.call('memory', 'forget', {'memoryId': public})
        self.assertNotIn('shared item', prefix())
        self.assertEqual(self.call('persona', 'retire', {'ruleId': rule, 'reason': 'test'})['status'], 'retired')

    def test_concrete_trial_is_queried_explicitly_without_changing_shared_prefix(self):
        from multi_freehand.runtime import config as cfg, prompts

        shutil.copytree(PLUGINS / '_shared', self.home / 'plugins/_shared')
        for plugin in ('persona', 'memory'):
            shutil.copytree(PLUGINS / 'internal' / plugin, self.home / 'plugins/internal' / plugin,
                            dirs_exist_ok=True, ignore=shutil.ignore_patterns('state', '__pycache__'))
        record = {'id': 'chat-test', 'kind': 'chat', 'channel': 'local', 'account': 'default'}
        other = {**record, 'id': 'chat-other'}
        for item in (record, other):
            cfg.write_agent_record(self.home, item)
        prefix = lambda r=record: prompts.turn_prefix(self.home, r)
        practice = {'when': 'user shares a small success', 'action': 'name the part they are pleased about',
                    'check': 'did I add unasked advice?'}
        rule, evidence = self.setup_rule(practice)
        initial = prefix()
        self.assertNotIn(practice['action'], initial)
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        trial_id = self.call('persona', 'start_trial', opts)['trialId']
        rendered = prefix()
        self.assertEqual(rendered, initial)
        selected = self.call('persona', 'select', {'scenario': 'share'})['rule']
        self.assertEqual(selected['trialId'], trial_id)
        self.assertEqual(selected['practice'], practice)
        self.assertNotIn('respond to the shared item', rendered)
        self.assertNotIn('source-only', rendered)
        self.assertNotIn(practice['action'], prefix(other))
        self.assertFalse(self.call('persona', 'read')['learning'][0].get('applications'))
        args = {'ruleId': rule, 'reference': 'fixture:response-17', 'scenario': 'share', 'trialId': trial_id}
        self.call('persona', 'applied', args, error='change')
        app = self.call('persona', 'applied', {**args, 'change': 'Started with their success; stopped before advice.'})
        self.assertEqual(app['outcome'], 'unknown')
        self.assertEqual(app, self.call('persona', 'applied', args))
        self.call('persona', 'applied', {**args, 'change': 'Other account of the same response'}, error='different change')
        self.call('persona', 'promote', opts, error='positive explicit')
        self.call('memory', 'forget', {'memoryId': evidence})
        self.assertNotIn(practice['action'], prefix())
        self.assertNotIn('respond to the shared item', prefix())

    def test_select_is_read_only_and_abstains_outside_usable_scope(self):
        practice = {'when': 'just sharing', 'action': 'name a detail', 'check': 'no unasked advice'}
        rule, source = self.setup_rule(practice)
        state = self.home / 'plugins/internal/persona/state/state.json'
        def select(scenario='share', **kwargs):
            return self.call('persona', 'select', {'scenario': scenario}, **kwargs)['rule']
        self.assertIsNone(select())
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        trial_id = self.call('persona', 'start_trial', opts)['trialId']
        before = state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns
        self.assertEqual(select(), {'ruleId': rule, 'status': 'trial', 'practice': practice,
                                   'selectedBy': 'chat_scope + explicit_scenario', 'evidenceIds': [source],
                                   'trialId': trial_id})
        self.assertIsNone(select('help'))
        self.assertIsNone(select('unknown'))
        self.assertIsNone(select(agent='chat-other'))
        self.assertIsNone(select(agent='task-test'))
        self.call('persona', 'select', {}, error='scenario')
        self.assertEqual(before, (state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns))
        data = json.loads(state.read_text())
        data['learning'][0]['trialUntil'] = 1
        state.write_text(json.dumps(data))
        self.assertIsNone(select())
        self.call('persona', 'start_trial', opts)
        self.assertIsNotNone(select())
        self.call('memory', 'forget', {'memoryId': source})
        self.assertIsNone(select())

    def test_select_prioritizes_matching_trial_over_matching_active(self):
        practice = {'when': 'just sharing', 'action': 'name a detail', 'check': 'no unasked advice'}
        active, _ = self.setup_rule(practice)
        opts = {'ruleId': active, 'confirm': True, 'reason': 'fixture'}
        trial_id = self.call('persona', 'start_trial', opts)['trialId']
        app = self.call('persona', 'applied', {'ruleId': active, 'reference': 'fixture:response',
                                               'scenario': 'share', 'change': 'named detail first',
                                               'trialId': trial_id})
        self.call('persona', 'feedback', {'ruleId': active, 'applicationId': app['applicationId'],
                                               'outcome': 'positive', 'note': 'fixture', 'source': 'fixture:user'})
        self.call('persona', 'promote', opts)
        trial, _ = self.setup_rule(practice)
        self.call('persona', 'start_trial', {**opts, 'ruleId': trial})
        select = lambda: self.call('persona', 'select', {'scenario': 'share'})['rule']
        self.assertEqual(select()['ruleId'], trial)
        self.call('persona', 'retire', {'ruleId': trial, 'reason': 'fixture'})
        self.assertEqual(select()['ruleId'], active)

    def test_derived_experience_must_keep_reviewed_sources_to_drive_a_rule(self):
        leaf = self.call('memory', 'add', {'kind': 'event', 'scope': 'global',
                                          'text': 'original private-to-test prose'})['memoryId']
        lesson = self.call('memory', 'add', {'kind': 'experience', 'scope': 'global',
                                            'text': 'derived summary'})['memoryId']
        rule = self.call('persona', 'observe', {'text': 'focus on the changed action',
                                              'why': 'fixture', 'source': 'fixture'})['ruleId']
        practice = {'when': 'asked to correct', 'action': 'say what was wrong', 'check': 'state the updated answer'}
        self.call('persona', 'attach_evidence', {'ruleId': rule, 'scenario': 'correction',
                                               'memoryIds': [lesson], 'practice': practice})
        start = {'ruleId': rule, 'reason': 'fixture', 'confirm': True}
        select = lambda: self.call('persona', 'select', {'scenario': 'correction'})['rule']
        prefix = lambda: self.call('persona', 'chat_turn_prefix')
        self.call('persona', 'start_trial', start, error='current review')
        self.assertEqual(self.call('persona', 'read')['learning'][0]['status'], 'candidate')
        self.assertIsNone(select())
        self.call('memory', 'review', {'memoryId': lesson, 'action': 'promote',
                                      'promoteCriteria': 'fixture', 'evidence': [leaf]})
        trial_id = self.call('persona', 'start_trial', start)['trialId']
        self.assertEqual(select()['ruleId'], rule)
        self.assertIn(practice['action'], prefix())
        self.assertNotIn('derived summary', prefix())
        self.assertNotIn('private-to-test prose', prefix())
        app = {'ruleId': rule, 'scenario': 'correction', 'change': 'named the original error', 'trialId': trial_id}
        applied = self.call('persona', 'applied', {**app, 'reference': 'fixture:old'})
        self.call('persona', 'feedback', {'ruleId': rule, 'applicationId': applied['applicationId'],
                   'outcome': 'positive', 'source': 'fixture:user', 'note': 'fixture'})
        self.call('persona', 'promote', start)
        self.assertEqual(select()['status'], 'active')
        self.call('memory', 'forget', {'memoryId': leaf})
        self.assertEqual(self.call('memory', 'get', {'memoryId': lesson})['status'], 'verified')
        self.assertIsNone(select())
        self.assertNotIn(practice['action'], prefix())
        self.call('persona', 'applied', {**app, 'reference': 'fixture:new'}, error='current review')
        self.assertEqual(self.call('persona', 'applied', {**app, 'reference': 'fixture:old'})['outcome'], 'positive')

    def test_invalid_structured_practice_does_not_enter_state(self):
        rule, evidence = self.setup_rule()
        args = {'ruleId': rule, 'memoryIds': [evidence], 'scenario': 'share'}
        for invalid in (None, {'when': 'x', 'action': 'y'},
                        {'when': 'x', 'action': 'y', 'check': ''},
                        {'when': 'x', 'action': 'y' * 161, 'check': 'z'}):
            with self.subTest(invalid=invalid):
                self.call('persona', 'attach_evidence', {**args, 'practice': invalid}, error='practice')
        good = {'when': 'x', 'action': 'y\nz', 'check': 'one observable output'}
        record = self.call('persona', 'attach_evidence', {**args, 'practice': good})
        self.assertEqual(record['practice']['action'], 'y z')
        self.assertEqual(self.call('persona', 'attach_evidence', args)['practice']['action'], 'y z')

    def test_changing_structured_candidate_scenario_requires_explicit_practice(self):
        old = {'when': 'sharing good news', 'action': 'acknowledge a detail', 'check': 'no unasked advice'}
        rule, evidence = self.setup_rule(old)
        args = {'ruleId': rule, 'memoryIds': [evidence], 'scenario': 'correction'}
        state = self.home / 'plugins/internal/persona/state/state.json'
        before = state.read_bytes()
        self.call('persona', 'attach_evidence', args, error='requires practice')
        self.assertEqual(before, state.read_bytes())
        updated = {'when': 'a claim is challenged', 'action': 'name the claim and check it',
                   'check': 'do not answer a different claim'}
        self.assertEqual(self.call('persona', 'attach_evidence', {**args, 'practice': updated})['practice'], updated)
        self.assertIsNone(self.call('persona', 'select', {'scenario': 'correction'})['rule'])
        self.call('persona', 'start_trial', {'ruleId': rule, 'confirm': True, 'reason': 'fixture'})
        self.assertIsNone(self.call('persona', 'select', {'scenario': 'share'})['rule'])
        self.assertEqual(self.call('persona', 'select', {'scenario': 'correction'})['rule']['practice'], updated)
        prefix = self.call('persona', 'chat_turn_prefix')
        self.assertIn(updated['action'], prefix)
        self.assertNotIn(old['action'], prefix)

    def test_expired_trial_can_restart(self):
        rule, _ = self.setup_rule()
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'test', 'hours': 1}
        self.call('persona', 'start_trial', opts)
        state = self.home / 'plugins/internal/persona/state/state.json'
        data = json.loads(state.read_text())
        data['learning'][0]['trialUntil'] = 1
        state.write_text(json.dumps(data))
        self.assertNotIn('shared item', self.call('persona', 'chat_turn_prefix'))
        self.assertEqual(self.call('persona', 'start_trial', opts)['status'], 'trial')

    def test_delayed_application_does_not_count_for_a_restarted_trial(self):
        practice = {'when': 'during a share', 'action': 'respond to a detail', 'check': 'first sentence'}
        rule, _ = self.setup_rule(practice)
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        first = self.call('persona', 'start_trial', opts)['trialId']
        args = {'ruleId': rule, 'scenario': 'share', 'change': 'named their example first'}
        old_args = {**args, 'reference': 'fixture:original', 'trialId': first}
        old = self.call('persona', 'applied', old_args)
        state = self.home / 'plugins/internal/persona/state/state.json'
        data = json.loads(state.read_text())
        data['learning'][0]['trialUntil'] = 1
        state.write_text(json.dumps(data))
        second = self.call('persona', 'start_trial', opts)['trialId']
        self.assertNotEqual(first, second)
        before = state.read_bytes()
        delayed = {**args, 'reference': 'fixture:late-arrival'}
        self.call('persona', 'applied', {**delayed, 'trialId': first}, error='trialId')
        self.call('persona', 'applied', delayed, error='trialId')
        self.call('persona', 'applied', {**old_args, 'trialId': second}, error='trialId')
        self.assertEqual(self.call('persona', 'applied', old_args), old)
        self.assertEqual(state.read_bytes(), before)
        self.call('persona', 'feedback', {'ruleId': rule, 'applicationId': old['applicationId'],
                   'outcome': 'positive', 'source': 'fixture:earlier-feedback', 'note': 'fixture'})
        self.call('persona', 'promote', opts, error='positive explicit')
        prefix = self.call('persona', 'chat_turn_prefix')
        self.assertIn(second, prefix)
        self.assertNotIn(first, prefix)
        self.assertEqual(self.call('persona', 'select', {'scenario': 'share'})['rule']['trialId'], second)
        current = {**args, 'reference': 'fixture:later-response', 'trialId': second}
        new = self.call('persona', 'applied', current)
        self.assertEqual((new['trialId'], new['outcome']), (second, 'unknown'))
        self.call('persona', 'feedback', {'ruleId': rule, 'applicationId': new['applicationId'],
                   'outcome': 'positive', 'source': 'fixture:recent-feedback', 'note': 'fixture'})
        self.assertEqual(self.call('persona', 'promote', opts)['status'], 'active')
        active_app = self.call('persona', 'applied', {**current, 'reference': 'fixture:active-response'})
        self.assertEqual(active_app['trialId'], second)
        self.assertEqual(self.call('persona', 'applied', old_args)['outcome'], 'positive')

    def test_retry_of_explicit_feedback_preserves_evidence_and_order(self):
        rule, _ = self.setup_rule()
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        trial = self.call('persona', 'start_trial', opts)['trialId']
        args = {'ruleId': rule, 'scenario': 'share', 'trialId': trial}
        original = self.call('persona', 'applied', {**args, 'reference': 'fixture:first-action'})
        other = self.call('persona', 'applied', {**args, 'reference': 'fixture:other-action'})
        feedback = {'ruleId': rule, 'applicationId': original['applicationId'], 'note': 'fixture'}
        positive = {**feedback, 'outcome': 'positive', 'source': 'fixture:first-reply'}
        self.call('persona', 'feedback', positive)
        negative = {**feedback, 'outcome': 'negative', 'source': 'fixture:second-reply'}
        before = self.call('persona', 'feedback', negative)
        state_path = self.home / 'plugins/internal/persona/state/state.json'
        saved = state_path.read_bytes()
        self.assertEqual(self.call('persona', 'feedback', {**positive, 'note': 'retry'}), before)
        self.call('persona', 'feedback', {**positive, 'outcome': 'negative'}, error='different application or outcome')
        self.call('persona', 'feedback', {**positive, 'applicationId': other['applicationId']},
                  error='different application or outcome')
        self.call('persona', 'feedback', positive, agent='chat-other', error='another Chat')
        self.assertEqual(state_path.read_bytes(), saved)
        self.assertEqual(self.call('persona', 'applied', {**args, 'reference': 'fixture:first-action'})['outcome'],
                         'negative')
        self.call('persona', 'promote', opts, error='negative feedback')
        replacement = self.call('persona', 'feedback', {**positive, 'source': 'fixture:third-reply'})
        self.assertEqual(len(replacement['feedback']), 3)
        self.call('persona', 'promote', opts, error='negative feedback')

    def test_unknown_feedback_does_not_evict_explicit_feedback_or_its_identity(self):
        rule, _ = self.setup_rule()
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        trial = self.call('persona', 'start_trial', opts)['trialId']
        application = self.call('persona', 'applied', {'ruleId': rule, 'reference': 'fixture:action',
                                                       'scenario': 'share', 'trialId': trial})
        args = {'ruleId': rule, 'applicationId': application['applicationId'], 'note': 'fixture'}
        positive = {**args, 'outcome': 'positive', 'source': 'fixture:reply'}
        explicit = self.call('persona', 'feedback', positive)['feedback'][0]
        for i in range(21):
            before = self.call('persona', 'feedback', {**args, 'outcome': 'unknown', 'note': str(i)})
        self.assertEqual(len(before['feedback']), 21)
        self.assertEqual(before['feedback'][0], explicit)
        self.assertEqual(before['feedback'][1]['note'], '1')
        self.assertEqual(self.call('persona', 'feedback', positive), before)
        self.assertEqual(self.call('persona', 'promote', opts)['status'], 'active')

    def test_mixed_evidence_requires_a_new_trial_regardless_of_order(self):
        rule, _ = self.setup_rule()
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        state = self.home / 'plugins/internal/persona/state/state.json'
        def restart():
            data = json.loads(state.read_text())
            data['learning'][0]['trialUntil'] = 1
            state.write_text(json.dumps(data))
            return self.call('persona', 'start_trial', opts)['trialId']
        def apply(trial, ref):
            return self.call('persona', 'applied', {'ruleId': rule, 'scenario': 'share', 'trialId': trial,
                                                    'reference': ref})['applicationId']
        def feedback(app, outcome, ref):
            return self.call('persona', 'feedback', {'ruleId': rule, 'applicationId': app,
                                                      'outcome': outcome, 'source': ref, 'note': 'fixture'})
        first = self.call('persona', 'start_trial', opts)['trialId']
        app1 = apply(first, 'fixture:first')
        feedback(app1, 'positive', 'fixture:first-positive')
        feedback(app1, 'negative', 'fixture:first-negative')

        second = restart()
        app2 = apply(second, 'fixture:second')
        app3 = apply(second, 'fixture:third')
        # Different apps and distinct locators; a newly registered positive doesn't settle a negative.
        feedback(app2, 'negative', 'fixture:second-negative')
        feedback(app3, 'positive', 'fixture:third-positive')
        self.call('persona', 'promote', opts, error='negative feedback')
        feedback(app3, 'negative', 'fixture:third-negative')
        self.call('persona', 'promote', opts, error='negative feedback')
        self.assertEqual(self.call('persona', 'read')['learning'][0]['status'], 'trial')
        third = restart()
        app4 = apply(third, 'fixture:fourth')
        feedback(app4, 'positive', 'fixture:fourth-positive')
        feedback(app2, 'negative', 'fixture:second-late-negative')
        self.assertEqual(self.call('persona', 'promote', opts)['status'], 'active')

    def test_explicit_feedback_limit_preserves_old_locators_for_retry(self):
        rule, _ = self.setup_rule()
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        trial = self.call('persona', 'start_trial', opts)['trialId']
        application = self.call('persona', 'applied', {'ruleId': rule, 'reference': 'fixture:action',
                                                       'scenario': 'share', 'trialId': trial})
        args = {'ruleId': rule, 'applicationId': application['applicationId'], 'note': 'fixture', 'outcome': 'negative'}
        state = self.home / 'plugins/internal/persona/state/state.json'
        seeded = json.loads(state.read_text())
        row = next(r for r in seeded['learning'] if r['ruleId'] == rule)
        row['feedback'] = [dict(applicationId=application['applicationId'], note='fixture',
                                outcome='negative', source=f'fixture:{i}', at=i) for i in range(49)]
        row['applications'][0]['outcome'] = 'negative'
        state.write_text(json.dumps(seeded))
        last = self.call('persona', 'feedback', {**args, 'outcome': 'positive', 'source': 'fixture:last'})
        self.assertEqual(len(last['feedback']), 50)
        self.call('persona', 'feedback', {**args, 'source': 'fixture:full'},
                  error='Explicit feedback limit reached')
        self.assertEqual(self.call('persona', 'feedback', {**args, 'source': 'fixture:0'}), last)
        self.call('persona', 'promote', opts, error='Explicit feedback limit reached')

    def test_trial_report_shows_only_current_trial_and_does_not_write(self):
        practice = {'when': 'sharing', 'action': 'name a detail', 'check': 'first sentence'}
        rule, source = self.setup_rule(practice)
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        state = self.home / 'plugins/internal/persona/state/state.json'
        def report(**kwargs):
            return self.call('persona', 'trial_report', {'ruleId': rule}, **kwargs)
        candidate = report()
        self.assertEqual((candidate['phase'], candidate['trialId'], candidate['applications'],
                          candidate['feedbackGate']), ('not_started', None, [], 'not_trial'))
        report(agent='chat-other', error='another Chat')
        trial = self.call('persona', 'start_trial', opts)['trialId']
        running = report()
        self.assertEqual((running['phase'], running['trialId'], running['feedbackGate']),
                         ('running', trial, 'no_application'))
        args = {'ruleId': rule, 'scenario': 'share', 'trialId': trial,
                'reference': 'fixture:old-action', 'change': 'Named the detail first.'}
        app = self.call('persona', 'applied', args)
        application = report()['applications'][0]
        self.assertEqual(application, {'applicationId': app['applicationId'], 'reference': args['reference'],
                                       'change': args['change'], 'feedback': 'unknown'})
        self.assertEqual(report()['feedbackGate'], 'no_explicit_feedback')
        for outcome in ('negative', 'positive'):
            self.call('persona', 'feedback', {'ruleId': rule, 'applicationId': app['applicationId'],
                      'outcome': outcome, 'source': 'fixture:feedback-' + outcome, 'note': 'not in report'})
        before = state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns
        mixed = report()
        self.assertEqual((mixed['applications'][0]['feedback'], mixed['feedbackGate']), ('mixed', 'negative_feedback'))
        self.assertNotIn('fixture:feedback', json.dumps(mixed))
        self.assertNotIn('not in report', json.dumps(mixed))
        self.assertEqual((state.read_bytes(), state.stat().st_ino, state.stat().st_mtime_ns), before)
        self.call('persona', 'promote', opts, error='negative feedback')
        seeded = json.loads(state.read_text())
        seeded['learning'][0]['trialUntil'] = 1
        state.write_text(json.dumps(seeded))
        self.assertEqual(report()['phase'], 'ended')
        new_trial = self.call('persona', 'start_trial', opts)['trialId']
        restarted = report()
        self.assertEqual((restarted['trialId'], restarted['applications'], restarted['feedbackGate']),
                         (new_trial, [], 'no_application'))
        fresh = self.call('persona', 'applied', {**args, 'trialId': new_trial, 'reference': 'fixture:fresh'})
        self.call('persona', 'feedback', {'ruleId': rule, 'applicationId': fresh['applicationId'],
                  'outcome': 'positive', 'source': 'fixture:new-positive', 'note': 'not in report'})
        self.call('memory', 'forget', {'memoryId': source})
        stale = report()
        self.assertEqual(stale['feedbackGate'], 'positive_without_negative')
        self.assertFalse(stale['sourcesAvailable'])
        self.assertEqual(stale['applications'][0]['reference'], 'fixture:fresh')
        self.call('persona', 'promote', opts, error='global observations')

    def test_trial_report_does_not_mix_active_applications_with_trial(self):
        rule, _ = self.setup_rule()
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'fixture'}
        trial = self.call('persona', 'start_trial', opts)['trialId']
        action = {'ruleId': rule, 'scenario': 'share', 'trialId': trial}
        old = self.call('persona', 'applied', {**action, 'reference': 'fixture:trial'})
        self.call('persona', 'feedback', {'ruleId': rule, 'applicationId': old['applicationId'], 'note': 'fixture',
                  'source': 'fixture:positive', 'outcome': 'positive'})
        active = self.call('persona', 'promote', opts)
        self.call('persona', 'applied', {**action, 'reference': 'fixture:active'})
        def report():
            return self.call('persona', 'trial_report', {'ruleId': rule})
        self.assertEqual(report()['phase'], 'active')
        self.assertEqual(report()['feedbackGate'], 'not_trial')
        self.assertEqual([x['reference'] for x in report()['applications']], ['fixture:trial'])
        state = self.home / 'plugins/internal/persona/state/state.json'
        data = json.loads(state.read_text())
        for i, row in enumerate(data['learning'][0]['applications']):
            row.pop('phase')
            row['at'] = active['promotedAt'] - 1 + i  # Legacy equal timestamps are intentionally ambiguous.
        state.write_text(json.dumps(data))
        self.assertEqual([x['reference'] for x in report()['applications']], ['fixture:trial'])
        self.call('persona', 'retire', {'ruleId': rule, 'reason': 'fixture'})
        self.assertEqual(report()['phase'], 'retired')
        self.assertEqual([x['reference'] for x in report()['applications']], ['fixture:trial'])

    def test_unbound_candidate_cannot_skip_trial_and_remains_attachable(self):
        text = 'candidate without evidence'
        rule = self.call('persona', 'observe', {'text': text, 'source': 'test', 'why': 'test'})['ruleId']
        opts = {'ruleId': rule, 'confirm': True, 'reason': 'test'}
        state = self.home / 'plugins/internal/persona/state/state.json'
        before = state.read_bytes()
        self.call('persona', 'promote', opts, error='attach evidence')
        self.assertEqual(before, state.read_bytes())
        for agent in ('chat-test', 'chat-other'):
            self.assertNotIn(text, self.call('persona', 'chat_turn_prefix', agent=agent))
        source = self.call('memory', 'add', {'kind': 'event', 'scope': 'global', 'text': 'fixture'})['memoryId']
        self.call('persona', 'attach_evidence', {'ruleId': rule, 'memoryIds': [source], 'scenario': 'share'})
        self.call('persona', 'promote', opts, error='positive explicit')
        self.call('persona', 'start_trial', opts)
        self.assertIn(text, self.call('persona', 'chat_turn_prefix'))
        self.assertNotIn(text, self.call('persona', 'chat_turn_prefix', agent='chat-other'))

    def test_preexisting_global_active_habit_still_displays_and_can_retire(self):
        legacy = self.call('persona', 'observe', {'text': 'legacy habit', 'source': 'test', 'why': 'test'})
        state = self.home / 'plugins/internal/persona/state/state.json'
        data = json.loads(state.read_text())
        data['learning'][0]['status'] = 'active'  # fixture for a previously persisted active record
        state.write_text(json.dumps(data))
        for agent in ('chat-test', 'chat-other'):
            self.assertIn('legacy habit', self.call('persona', 'chat_turn_prefix', agent=agent))
        self.call('persona', 'retire', {'ruleId': legacy['ruleId'], 'reason': 'test'})
        self.assertNotIn('legacy habit', self.call('persona', 'chat_turn_prefix'))


if __name__ == '__main__':
    unittest.main()
