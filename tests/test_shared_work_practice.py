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

PROJECT = Path(__file__).resolve().parents[1]
EDITOR = 'chat-local-default'


class SharedWorkPracticeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.plugin = self.home/'plugins/internal/memory'
        for relative in ('_shared', 'internal/memory'):
            shutil.copytree(PROJECT/'plugins'/relative, self.home/'plugins'/relative,
                            ignore=shutil.ignore_patterns('state', '__pycache__'))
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

    def test_explicit_shared_rule_changes_normal_prefix_for_each_chat_not_tasks(self):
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
                if self.agents[aid]['kind'] == 'chat':
                    for text in (*self.practice.values(), lesson, 'WHOLE_BOUNDARY'):
                        self.assertIn(text, prefix)
                else:
                    self.assertNotIn('跨渠道工作检查', prefix)
                for text in ('ORIGINAL_SOURCE_BODY', 'FULL_LESSON_BODY', 'RAW_CRITERIA', event):
                    self.assertNotIn(text, prefix)
        self.assertEqual(old, (self.state.read_bytes(), self.state.stat().st_mtime_ns))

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

    def test_withdraw_rereview_and_expiring_source_stop_projection_without_fallback(self):
        a, e = self.ready()
        b, f = self.ready()
        self.review(a, e)
        self.review(b, f)
        self.publish(a)
        self.publish(b)
        prefix = self.prefix('chat-bili-test')
        self.assertIn(b, prefix)
        self.assertNotIn(a, prefix)
        self.review(b, f)
        self.assertNotIn('跨渠道工作检查', self.prefix('chat-bili-test'))
        self.publish(b)
        state = json.loads(self.state.read_text())
        next(r for r in state['memories'] if r['memoryId']==f)['learnedAt'] = int(time.time()*1000)-9*86400000
        self.state.write_text(json.dumps(state))
        self.assertNotIn('跨渠道工作检查', self.prefix('chat-bili-test'))
        self.publish(a)
        self.assertTrue(self.cli('share_practice', {'memoryId':a, 'action':'withdraw'})['withdrawn'])
        self.assertFalse(self.cli('share_practice', {'memoryId':a, 'action':'withdraw'})['withdrawn'])
        self.assertNotIn('跨渠道工作检查', self.prefix('chat-bili-test'))
        self.publish(a)
        self.cli('forget', {'memoryId':e})
        self.assertNotIn('跨渠道工作检查', self.prefix('chat-bili-test'))
