import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from multi_freehand.runtime import config as cfg, plugins, prompts

EDITOR = 'chat-local-default'


class SharedWorkPracticeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.plugin = self.home/'plugins/internal/memory'
        # Use the real installer, including standalone plugin support modules.
        plugins.install_bundled(self.home)
        self.agents = {}
        for aid, kind, ch in ((EDITOR, 'chat', 'local'), ('chat-bili-test', 'chat', 'bili'),
                              ('chat-github-test', 'chat', 'github'), ('task-1', 'task', None)):
            self.agents[aid] = {'id':aid, 'kind':kind, **({'channel':ch, 'account':'test'} if ch else {})}
            cfg.write_agent_record(self.home, self.agents[aid])
        self.state = self.plugin/'state'/'state.json'
        self.practice = {'when':'WORK_CONDITION_1', 'action':'NEXT_CONCRETE_STEP', 'check':'INDEPENDENT_CHECK'}

    def cli(self, op, args, aid=EDITOR, error=None):
        p = subprocess.run([sys.executable, str(self.plugin/'cli.py'), op, json.dumps(args)],
                           env={**os.environ, 'MULTI_FREEHAND_HOME':str(self.home),
                                'MULTI_FREEHAND_AGENT':'agent:'+aid}, capture_output=True, text=True, timeout=5)
        if error:
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(error, p.stderr)
            return None
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def prefix(self, aid):
        return prompts.turn_prefix(self.home, self.agents[aid])

    def preview(self):
        result = subprocess.run([sys.executable, str(self.plugin/'cli.py'), 'chat_turn_prefix'],
                                env={**os.environ, 'MULTI_FREEHAND_HOME':str(self.home),
                                     'MULTI_FREEHAND_AGENT':'agent:'+EDITOR},
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def ready(self, *, scope='global', boundary='WHOLE_BOUNDARY'):
        event = self.cli('add', {'kind':'event', 'scope':scope, 'text':'ORIGINAL_SOURCE_BODY'})['memoryId']
        lesson = self.cli('add', {'kind':'experience', 'scope':scope, 'text':'FULL_LESSON_BODY',
                                 'boundary':boundary})['memoryId']
        return lesson, event

    def review(self, lesson, event):
        return self.cli('review', {'memoryId':lesson, 'action':'promote',
                                   'promoteCriteria':'RAW_CRITERIA', 'evidence':[event]})

    def publish(self, lesson, **kwargs):
        args = {'memoryId':lesson, 'action':'publish', 'practice':kwargs.pop('practice', self.practice)}
        return self.cli('share_practice', args, **kwargs)

    def test_publication_is_queryable_without_implicitly_changing_shared_files(self):
        lesson, event = self.ready()
        self.publish(lesson, error='current global')
        self.review(lesson, event)
        self.assertNotIn('跨渠道工作检查', self.prefix('chat-bili-test'))
        self.publish(lesson, aid='chat-bili-test', error='local editor')
        self.publish(lesson)
        old = (self.state.read_bytes(), self.state.stat().st_mtime_ns)
        for aid in self.agents:
            with self.subTest(aid=aid):
                prefix = self.prefix(aid)
                for text in (*self.practice.values(), lesson, 'WHOLE_BOUNDARY'):
                    self.assertNotIn(text, prefix)
                for text in ('ORIGINAL_SOURCE_BODY', 'FULL_LESSON_BODY', 'RAW_CRITERIA', event):
                    self.assertNotIn(text, prefix)
        self.assertEqual(old, (self.state.read_bytes(), self.state.stat().st_mtime_ns))
        for text in (*self.practice.values(), lesson, 'WHOLE_BOUNDARY'):
            self.assertIn(text, self.preview())
        cfg.write_text(self.home/'shared/plugins/memory/CHAT_PREFIX.md', "EXPLICIT SHARED STATE")
        for aid in self.agents:
            self.assertEqual('EXPLICIT SHARED STATE' in self.prefix(aid), self.agents[aid]['kind'] == 'chat')

    def test_private_long_multiline_and_control_text_are_not_published(self):
        private, event = self.ready(scope='line')
        self.review(private, event)
        self.publish(private, error='current global')
        lesson, event = self.ready(boundary='长'*241)
        self.review(lesson, event)
        self.publish(lesson, error='boundary exceeds')
        lesson, event = self.ready()
        self.review(lesson, event)
        for text in ('line\nnext', 'line\u202enext', 'line\u2028next'):
            self.publish(lesson, practice={**self.practice, 'action':text}, error='single line')
        self.assertNotIn('跨渠道工作检查', self.prefix(EDITOR))

    def test_identical_retry_keeps_version_but_republication_changes_it(self):
        lesson, event = self.ready()
        self.review(lesson, event)
        original = self.publish(lesson)
        first_prefix = self.preview()
        self.assertEqual(self.publish(lesson), original)
        self.assertEqual(self.preview(), first_prefix)
        self.cli('share_practice', {'memoryId': lesson, 'action': 'withdraw'})
        self.assertNotIn('跨渠道工作检查', self.preview())
        republished = self.publish(lesson)
        self.assertNotEqual(republished['publicationId'], original['publicationId'])
        self.assertEqual(self.publish(lesson), republished)
        self.assertNotEqual(self.preview(), first_prefix)
        for text in (*self.practice.values(), 'WHOLE_BOUNDARY'):
            self.assertIn(text, self.preview())

    def test_legacy_publication_keeps_revision_until_replaced(self):
        lesson, event = self.ready()
        self.review(lesson, event)
        self.publish(lesson)
        state = json.loads(self.state.read_text())
        legacy = state['sharedPractice']
        legacy.pop('publicationId')
        self.state.write_text(json.dumps(state))
        identity = {'memoryId': lesson, 'reviewedAt': legacy['reviewedAt'],
                    'boundary': 'WHOLE_BOUNDARY', 'evidence': [event], 'practice': self.practice}
        revision = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertIn(revision, self.preview())
        self.assertEqual(self.publish(lesson), legacy)
        self.assertIn(revision, self.preview())
        replacement = self.publish(lesson, practice={**self.practice, 'action': 'NEW_ACTION'})
        self.assertIn('publicationId', replacement)
        self.assertNotIn(revision, self.preview())
        self.assertIn('NEW_ACTION', self.preview())

    def test_withdraw_rereview_and_expiring_source_stop_projection_without_fallback(self):
        a, e = self.ready()
        b, f = self.ready()
        self.review(a, e)
        self.review(b, f)
        self.publish(a)
        self.publish(b)
        prefix = self.preview()
        self.assertIn(b, prefix)
        self.assertNotIn(a, prefix)
        self.review(b, f)
        self.assertNotIn('跨渠道工作检查', self.preview())
        self.publish(b)
        state = json.loads(self.state.read_text())
        next(r for r in state['memories'] if r['memoryId']==f)['learnedAt'] = int(time.time()*1000)-9*86400000
        self.state.write_text(json.dumps(state))
        self.assertNotIn('跨渠道工作检查', self.preview())
        self.publish(a)
        self.assertTrue(self.cli('share_practice', {'memoryId':a, 'action':'withdraw'})['withdrawn'])
        self.assertFalse(self.cli('share_practice', {'memoryId':a, 'action':'withdraw'})['withdrawn'])
        self.assertNotIn('跨渠道工作检查', self.preview())
        self.publish(a)
        self.cli('forget', {'memoryId':e})
        self.assertNotIn('跨渠道工作检查', self.preview())
