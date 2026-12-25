"""Offline Bilibili runtime polling and incremental raw-event tests."""
import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
import time
import os
import subprocess
import sys
import tempfile
import urllib.parse
from unittest.mock import patch


def delivery_md(rules):
    lines = ["| peer | sender | mode |", "| --- | --- | --- |"]
    for peer, entries in rules.items():
        for sender, mode in entries.items():
            lines.append(f"| {peer} | {sender} | {mode} |")
    return "\n".join(lines) + "\n"

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('bili_poll_cli', REPO / 'plugins/channel/bili/runtime.py')
bili = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bili)


class IsolatedPollHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"MULTI_FREEHAND_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)

class BiliListenTests(IsolatedPollHome):
    class FakeChild:
        def __init__(self, code=None):
            self.code = code
            self.terminated = 0
            self.killed = 0
            self.waits = 0

        def poll(self):
            return self.code

        def terminate(self):
            self.terminated += 1
            self.code = -15

        def kill(self):
            self.killed += 1
            self.code = -9

        def wait(self, timeout=None):
            self.waits += 1
            return self.code

    def test_manifest_has_no_router_poll_hook(self):
        manifest = json.loads((REPO / 'plugins/channel/bili/plugin.json').read_text())
        self.assertNotIn('poll', manifest)
        self.assertFalse(hasattr(bili, 'run_poll'))

    def test_listen_disabled_returns_without_starting_supervisor(self):
        with patch.object(bili.signal, 'signal'), \
             patch.object(bili, '_PollSupervisor') as supervisor:
            bili.listen('me', {'poll': {'enabled': False}})
        supervisor.assert_not_called()

    def test_supervisor_skips_once_then_kills_and_relaunches(self):
        first, second = self.FakeChild(), self.FakeChild()
        with patch.object(bili, '_spawn_poll_child', side_effect=[first, second]) as spawn, \
             patch.object(bili, '_poll_inflight_held', return_value=False):
            supervisor = bili._PollSupervisor('me')
            self.assertEqual(supervisor.tick(), 'started')
            self.assertEqual(supervisor.tick(), 'skipped')
            self.assertEqual(supervisor.tick(), 'restarted')
            self.assertEqual(first.terminated, 1)
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(supervisor.tick(), 'skipped')
        self.assertIs(supervisor.child, second)

    def test_supervisor_holds_when_inflight_outcome_is_unconfirmed(self):
        first = self.FakeChild()
        with patch.object(bili, '_spawn_poll_child', return_value=first) as spawn, \
             patch.object(bili, '_poll_inflight_held', return_value=True):
            supervisor = bili._PollSupervisor('me')
            self.assertEqual(supervisor.tick(), 'held')
            spawn.assert_not_called()
            self.assertEqual(supervisor.tick(), 'held')
            self.assertIsNone(supervisor.child)

    def test_supervisor_starts_new_poll_when_previous_finished(self):
        done, nxt = self.FakeChild(code=0), self.FakeChild()
        with patch.object(bili, '_spawn_poll_child', side_effect=[done, nxt]) as spawn, \
             patch.object(bili, '_clear_poll_inflight') as clear:
            supervisor = bili._PollSupervisor('me')
            self.assertEqual(supervisor.tick(), 'started')
            self.assertEqual(supervisor.tick(), 'started')
            self.assertEqual(spawn.call_count, 2)
            clear.assert_not_called()
        self.assertIs(supervisor.child, nxt)

    def test_supervisor_stop_terminates_running_child(self):
        child = self.FakeChild()
        with patch.object(bili, '_spawn_poll_child', return_value=child):
            supervisor = bili._PollSupervisor('me')
            supervisor.tick()
            supervisor.stop()
        self.assertEqual(child.terminated, 1)
        self.assertIsNone(supervisor.child)

    def test_listen_ticks_on_interval_until_stopped(self):
        events = []

        class StopEvent:
            def __init__(self):
                self.stopped = False

            def is_set(self):
                return self.stopped

            def set(self):
                self.stopped = True

            def wait(self, delay):
                events.append(('wait', delay))
                self.stopped = True
                return True

        fake_supervisor = SimpleNamespace(
            tick=lambda: events.append('tick'),
            stop=lambda: events.append('stop'),
        )
        with patch.object(bili.signal, 'signal'), \
             patch.object(bili.threading, 'Event', return_value=StopEvent()), \
             patch.object(bili.time, 'monotonic', return_value=100.0), \
             patch.object(bili, '_PollSupervisor', return_value=fake_supervisor):
            bili.listen('me', {'poll': {'enabled': True, 'intervalMs': 30000}})
        self.assertEqual(events, ['tick', ('wait', 30.0), 'stop'])

    def test_run_poll_once_uses_bounded_account_poll(self):
        ctx = SimpleNamespace(config={'accounts': {'me': {'poll': {'enabled': True}}}})
        state = copy.deepcopy(bili.SEED)
        out = io.StringIO()
        with patch.object(bili.c, 'Ctx', return_value=ctx), \
             patch.object(bili.c, 'load_state', return_value=state), \
             patch.object(bili.c, 'now_ms', return_value=100000), \
             patch.object(bili, '_poll_account', return_value=True) as poll, \
             contextlib.redirect_stdout(out):
            code = bili.run_poll_once('me')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {'complete': True})
        self.assertEqual(poll.call_args.args[0], 'me')
        self.assertEqual(poll.call_args.args[3], 100000)
        self.assertEqual(len(poll.call_args.args), 4)
        self.assertEqual(poll.call_args.args[1], {'poll': {'enabled': True}})

    def test_run_poll_once_reports_poll_error(self):
        ctx = SimpleNamespace(config={'accounts': {'me': {'poll': {'enabled': True}}}})
        err = io.StringIO()
        with patch.object(bili.c, 'Ctx', return_value=ctx), \
             patch.object(bili.c, 'load_state', return_value=copy.deepcopy(bili.SEED)), \
             patch.object(bili.c, 'now_ms', return_value=100000), \
             patch.object(bili, '_poll_account', side_effect=RuntimeError('mock API rejection')), \
             contextlib.redirect_stderr(err):
            code = bili.run_poll_once('me')
        self.assertEqual(code, 1)
        self.assertIn('mock API rejection', err.getvalue())


class BiliIncrementalTests(IsolatedPollHome):
    def test_manual_and_listener_poll_share_account_ownership(self):
        with bili._poll_owner('me'), bili._poll_owner('other'):
            with self.assertRaisesRegex(RuntimeError, 'already running'):
                self.poll(copy.deepcopy(bili.SEED), [], [])

    def test_account_profile_uses_nav(self):
        credential = {'sessdata': 's', 'bili_jct': 'j', 'buvid3': 'b', 'dedeuserid': '1'}
        with patch.object(bili, 'credentials', return_value=credential), \
             patch.object(bili.c, 'http_json', return_value={'code': 0, 'data': {'uname': '景湖小鱼仔', 'mid': 2}}) as http:
            self.assertEqual(
                bili.account_profile('me', {}),
                {'name': '景湖小鱼仔', 'title': 'Bilibili:景湖小鱼仔'},
            )
        self.assertEqual(http.call_args.args[0], 'https://api.bilibili.com/x/web-interface/nav')
        self.assertEqual(http.call_args.kwargs['timeout'], 25)
        with patch.object(bili, 'credentials', return_value={}):
            with self.assertRaisesRegex(ValueError, 'SESSDATA'):
                bili.account_profile('me', {})

    def poll(self, state, sessions, batches, replay=False, followed=('123',)):
        ctx = SimpleNamespace(config={'accounts': {'me': {'poll': {'replayUnread': replay}}}})
        with patch.object(bili.c, 'load_state', return_value=state), patch.object(bili, '_save_poll_state'), \
             patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value=set(followed)), \
             patch.object(bili, 'api', return_value={'session_list': sessions}), \
             patch.object(bili, '_messages', side_effect=batches), \
             patch.object(bili, '_replies', return_value={'items': []}), \
             patch.object(bili, '_ats', return_value={'items': []}), \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'mock-job'}) as inbound:
            result = bili.execute('poll', {'account': 'me'}, state, ctx)
        return result, inbound

    def test_initial_history_is_not_replayed(self):
        state = copy.deepcopy(bili.SEED)
        result, inbound = self.poll(state, [{'talker_id': 123, 'unread_count': 1}],
            [{'messages': [{'msg_seqno': 10, 'sender_uid': 123, 'content': '{"content":"old"}'}]}])
        self.assertEqual(result['received'], [])
        self.assertEqual(state['cursors']['me:123'], 10)
        inbound.assert_not_called()

    def test_old_cursor_skips_history_and_self_but_preserves_raw_new_event(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:123'] = 10
        raw = {'msg_seqno': 12, 'msg_key': 'new', 'sender_uid': 123,
               'content': '{"content":"new private message"}', 'msg_type': 1, 'extra': {'raw': True}}
        result, inbound = self.poll(state, [{'talker_id': 123}], [{'messages': [raw,
            {'msg_seqno': 10, 'sender_uid': 123}, {'msg_seqno': 11, 'sender_uid': 999}]}])
        self.assertEqual(len(result['received']), 1)
        inbound.assert_called_once_with(
            'bili', 'me', '123', raw, delivery='remind', description='new private message'
        )
        self.assertEqual(state['cursors']['me:123'], 12)
        self.assertEqual(state['outbox'], [])

    def test_pagination_recovers_messages_above_cursor(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:123'] = 1
        _, inbound = self.poll(state, [{'talker_id': 123}], [
            {'messages': [{'msg_seqno': 4, 'sender_uid': 123}], 'has_more': True},
            {'messages': [{'msg_seqno': 3, 'sender_uid': 123}, {'msg_seqno': 1, 'sender_uid': 123}]}])
        self.assertEqual([call.args[3]['msg_seqno'] for call in inbound.call_args_list], [3, 4])
        self.assertEqual(state['cursors']['me:123'], 4)

    def test_duplicate_event_is_not_delivered_twice(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:123'] = 1
        state['inbox'].append({'account': 'me', 'id': 'already-seen'})
        _, inbound = self.poll(state, [{'talker_id': 123}], [
            {'messages': [{'msg_seqno': 2, 'msg_key': 'already-seen', 'sender_uid': 123}]}])
        inbound.assert_not_called()
        self.assertEqual(state['cursors']['me:123'], 2)

    def test_private_message_delivery_defaults_by_followed_sender(self):
        rows = [{'msg_seqno': 11, 'msg_key': 'from-123', 'sender_uid': 123, 'content': '{"content":"a"}'}]
        for followed, expected in [(('123',), 'remind'), ((), 'queue')]:
            with self.subTest(expected=expected):
                state = copy.deepcopy(bili.SEED)
                state['cursors']['me:123'] = 10
                result, inbound = self.poll(
                    state, [{'talker_id': 123}], [{'messages': rows}], followed=followed)
                self.assertEqual(len(result['received']), 1)
                inbound.assert_called_once_with(
                    'bili', 'me', '123', rows[0], delivery=expected, description='a'
                )
                self.assertEqual(state['inbox'][0]['id'], 'from-123')


class BiliMessageContentTests(unittest.TestCase):
    def test_extracts_private_message_and_comment_content(self):
        self.assertEqual(
            bili.message_content_text({'msg_key': 'dm-1', 'content': '{"content":"私信内容"}'}),
            '私信内容',
        )
        self.assertEqual(
            bili.message_content_text({
                'id': '101',
                'item': {'subject_id': 123, 'source_id': 50, 'source_content': '评论内容'},
            }),
            '评论内容',
        )
        self.assertEqual(
            bili.message_content_text({'id': '102', 'content': '{"file_key":"file_123"}'}),
            '',
        )


class BiliCommentReplyTests(IsolatedPollHome):
    def poll(self, state, replies, replay=False, followed=('5',)):
        ctx = SimpleNamespace(config={'accounts': {'me': {'poll': {'replayUnread': replay}}}})
        pages = list(replies)

        def fake_replies(*args, **kwargs):
            return pages.pop(0) if pages else {'items': []}

        with patch.object(bili.c, 'load_state', return_value=state), \
             patch.object(bili, '_save_poll_state'), \
             patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value=set(followed)), \
             patch.object(bili, 'api', return_value={'session_list': []}), \
             patch.object(bili, '_replies', side_effect=fake_replies) as replies_api, \
             patch.object(bili, '_ats', return_value={'items': []}), \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'mock-job'}) as inbound:
            result = bili.execute('poll', {'account': 'me'}, state, ctx)
        return result, inbound, replies_api

    def row(self, notification_id, reply_time, source=None, root=50, mid='5', business=1):
        return {
            'id': notification_id,
            'reply_time': reply_time,
            'user': {'mid': mid, 'nickname': 'someone'},
            'item': {
                'business_id': business,
                'subject_id': 123,
                'root_id': root,
                'source_id': notification_id if source is None else source,
            },
        }

    def test_initial_reply_history_is_baseline_not_replayed(self):
        state = copy.deepcopy(bili.SEED)
        old = self.row(101, 10)
        result, inbound, _ = self.poll(
            state, [{'items': [old], 'cursor': {'is_end': True, 'id': 101, 'time': 10}}])
        self.assertEqual(result['received'], [])
        inbound.assert_not_called()
        self.assertEqual(state['cursors']['me:replies'], 101)

    def test_new_reply_is_delivered_with_symmetric_comment_peer(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        row = self.row(101, 20)
        row['extra'] = {'raw': True}
        result, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        self.assertEqual(len(result['received']), 1)
        inbound.assert_called_once_with('bili', 'me', 'comment:123:50:101', row, delivery='remind')
        self.assertEqual(state['cursors']['me:replies'], 101)
        self.assertEqual(state['inbox'][0]['scope'], 'comment')
        self.assertEqual(state['inbox'][0]['sender'], '5')
        self.assertFalse(state.get('pollInFlight', {}).get('me'))

    def test_followed_sender_defaults_to_remind_and_unfollowed_to_queue(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        rows = [self.row(101, 20, mid='7'), self.row(102, 30, mid='8')]
        result, inbound, _ = self.poll(
            state,
            [{'items': rows, 'cursor': {'is_end': True, 'id': 102, 'time': 30}}],
            followed=('7',),
        )
        self.assertEqual(len(result['received']), 2)
        self.assertEqual(
            [call.kwargs['delivery'] for call in inbound.call_args_list],
            ['remind', 'queue'],
        )

    def test_root_level_reply_peer_omits_duplicate_parent(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        row = self.row(101, 20, source=50)
        _, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        inbound.assert_called_once_with('bili', 'me', 'comment:123:50', row, delivery='remind')
        self.assertEqual(state['cursors']['me:replies'], 101)

    def test_self_and_invalid_replies_advance_cursor_without_delivery(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        invalid = self.row(102, 21, mid='5', business=12)
        invalid['item']['subject_id'] = 0
        rows = [invalid, self.row(101, 20, mid='999')]
        result, inbound, _ = self.poll(
            state, [{'items': rows, 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        self.assertEqual(result['received'], [])
        inbound.assert_not_called()
        self.assertEqual(state['cursors']['me:replies'], 102)

    def test_non_video_reply_is_delivered_with_kind_peer(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        row = self.row(101, 20, root=0)
        row['item'].update({'business_id': 17, 'subject_id': 999})
        result, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        self.assertEqual(len(result['received']), 1)
        inbound.assert_called_once_with('bili', 'me', 'comment:dynamic:999:101', row, delivery='remind')
        self.assertEqual(state['cursors']['me:replies'], 101)

    def test_reply_pages_back_to_stored_cursor_in_order(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        page1 = {'items': [self.row(103, 30), self.row(102, 20)],
                 'cursor': {'is_end': False, 'id': 102, 'time': 20}}
        page2 = {'items': [self.row(101, 10), self.row(100, 5)],
                 'cursor': {'is_end': True, 'id': 100, 'time': 5}}
        _, inbound, replies_api = self.poll(state, [page1, page2])
        self.assertEqual([call.args[3]['id'] for call in inbound.call_args_list], [101, 102, 103])
        self.assertEqual(replies_api.call_args_list[1].args[2:4], (102, 20))
        self.assertEqual(state['cursors']['me:replies'], 103)

    def test_replay_unread_delivers_first_page_on_initial_poll(self):
        state = copy.deepcopy(bili.SEED)
        row = self.row(101, 20)
        result, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': False, 'id': 101, 'time': 20}}], replay=True)
        self.assertEqual(len(result['received']), 1)
        inbound.assert_called_once_with('bili', 'me', 'comment:123:50:101', row, delivery='remind')
        self.assertEqual(state['cursors']['me:replies'], 101)


class BiliAtTests(IsolatedPollHome):
    def poll(self, state, ats, replay=False, followed=('5',)):
        ctx = SimpleNamespace(config={'accounts': {'me': {'poll': {'replayUnread': replay}}}})
        pages = list(ats)

        def fake_ats(*args, **kwargs):
            return pages.pop(0) if pages else {'items': []}

        with patch.object(bili.c, 'load_state', return_value=state), \
             patch.object(bili, '_save_poll_state'), \
             patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value=set(followed)), \
             patch.object(bili, 'api', return_value={'session_list': []}), \
             patch.object(bili, '_replies', return_value={'items': []}), \
             patch.object(bili, '_ats', side_effect=fake_ats) as ats_api, \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'mock-job'}) as inbound:
            result = bili.execute('poll', {'account': 'me'}, state, ctx)
        return result, inbound, ats_api

    def row(self, notification_id, at_time, source=555, root=0, mid='5', business=1):
        return {
            'id': notification_id,
            'at_time': at_time,
            'user': {'mid': mid, 'nickname': 'someone'},
            'item': {
                'business_id': business,
                'subject_id': 123,
                'root_id': root,
                'source_id': source,
            },
        }

    def test_initial_at_history_is_baseline_not_replayed(self):
        state = copy.deepcopy(bili.SEED)
        old = self.row(101, 10)
        result, inbound, _ = self.poll(
            state, [{'items': [old], 'cursor': {'is_end': True, 'id': 101, 'time': 10}}])
        self.assertEqual(result['received'], [])
        inbound.assert_not_called()
        self.assertEqual(state['cursors']['me:at'], 101)

    def test_new_top_level_at_is_delivered_with_symmetric_comment_peer(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:at'] = 100
        row = self.row(101, 20, source=555, root=0)
        result, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        self.assertEqual(len(result['received']), 1)
        inbound.assert_called_once_with('bili', 'me', 'comment:123:555', row, delivery='remind')
        self.assertEqual(state['cursors']['me:at'], 101)
        self.assertEqual(state['inbox'][-1]['scope'], 'comment')
        self.assertEqual(state['inbox'][-1]['sender'], '5')
        self.assertFalse(state.get('pollInFlight', {}).get('me'))

    def test_at_inside_subcomment_keeps_root_and_parent(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:at'] = 100
        row = self.row(101, 20, source=555, root=50)
        _, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        inbound.assert_called_once_with('bili', 'me', 'comment:123:50:555', row, delivery='remind')
        self.assertEqual(state['cursors']['me:at'], 101)

    def test_self_and_invalid_mentions_advance_cursor_without_delivery(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:at'] = 100
        invalid = self.row(102, 21, mid='5', business=12, source=0)
        rows = [invalid, self.row(101, 20, mid='999')]
        result, inbound, _ = self.poll(
            state, [{'items': rows, 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        self.assertEqual(result['received'], [])
        inbound.assert_not_called()
        self.assertEqual(state['cursors']['me:at'], 102)

    def test_mention_delivery_defaults_by_followed_sender(self):
        for followed, expected in [(('9',), 'remind'), ((), 'queue')]:
            with self.subTest(expected=expected):
                state = copy.deepcopy(bili.SEED)
                state['cursors']['me:at'] = 100
                row = self.row(101, 20, source=555, root=0, mid='9')
                result, inbound, _ = self.poll(
                    state,
                    [{'items': [row], 'cursor': {'is_end': True, 'id': 101, 'time': 20}}],
                    followed=followed,
                )
                self.assertEqual(len(result['received']), 1)
                inbound.assert_called_once_with(
                    'bili', 'me', 'comment:123:555', row, delivery=expected)

    def test_non_video_mention_is_delivered_with_kind_peer(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:at'] = 100
        row = self.row(101, 20, source=555, root=0, business=12)
        row['item']['subject_id'] = 999
        result, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': True, 'id': 101, 'time': 20}}])
        self.assertEqual(len(result['received']), 1)
        inbound.assert_called_once_with('bili', 'me', 'comment:article:999:555', row, delivery='remind')
        self.assertEqual(state['cursors']['me:at'], 101)

    def test_at_pages_back_to_stored_cursor_in_order(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:at'] = 100
        page1 = {'items': [self.row(103, 30), self.row(102, 20)],
                 'cursor': {'is_end': False, 'id': 102, 'time': 20}}
        page2 = {'items': [self.row(101, 10), self.row(100, 5)],
                 'cursor': {'is_end': True, 'id': 100, 'time': 5}}
        _, inbound, ats_api = self.poll(state, [page1, page2])
        self.assertEqual([call.args[3]['id'] for call in inbound.call_args_list], [101, 102, 103])
        self.assertEqual(ats_api.call_args_list[1].args[2:4], (102, 20))
        self.assertEqual(state['cursors']['me:at'], 103)

    def test_replay_unread_delivers_first_at_page_on_initial_poll(self):
        state = copy.deepcopy(bili.SEED)
        row = self.row(101, 20)
        result, inbound, _ = self.poll(
            state, [{'items': [row], 'cursor': {'is_end': False, 'id': 101, 'time': 20}}], replay=True)
        self.assertEqual(len(result['received']), 1)
        inbound.assert_called_once_with('bili', 'me', 'comment:123:555', row, delivery='remind')
        self.assertEqual(state['cursors']['me:at'], 101)

    def test_reply_and_at_feeds_deliver_with_symmetric_peers(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        state['cursors']['me:at'] = 100
        reply = {
            'id': 101,
            'reply_time': 20,
            'user': {'mid': '5', 'nickname': 'someone'},
            'item': {'business_id': 1, 'subject_id': 123, 'root_id': 50, 'source_id': 101},
        }
        mention = self.row(102, 30, source=555, root=0, mid='6')
        ctx = SimpleNamespace(config={'accounts': {'me': {'poll': {}}}})
        with patch.object(bili.c, 'load_state', return_value=state), \
             patch.object(bili, '_save_poll_state'), \
             patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value={'5'}), \
             patch.object(bili, 'api', return_value={'session_list': []}), \
             patch.object(bili, '_replies', return_value={'items': [reply]}), \
             patch.object(bili, '_ats', return_value={'items': [mention]}), \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'mock-job'}) as inbound:
            bili.execute('poll', {'account': 'me'}, state, ctx)
        self.assertEqual(
            [call.args[2] for call in inbound.call_args_list],
            ['comment:123:50:101', 'comment:123:555'],
        )
        self.assertEqual(state['cursors']['me:replies'], 101)
        self.assertEqual(state['cursors']['me:at'], 102)

    def test_resume_after_replies_done_skips_replies_fetch(self):
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        state['cursors']['me:at'] = 100
        state.setdefault('pollProgress', {})['me'] = {
            'pending': [],
            'replies': {'fresh': False, 'baseline': False, 'rows': [], 'ready': True, 'next': None},
            'at': {'fresh': False, 'baseline': False, 'rows': [], 'ready': False, 'next': None},
        }
        row = self.row(101, 20)
        ctx = SimpleNamespace(config={'accounts': {'me': {'poll': {}}}})
        with patch.object(bili.c, 'load_state', return_value=state), \
             patch.object(bili, '_save_poll_state'), \
             patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value={'5'}), \
             patch.object(bili, 'api', return_value={'session_list': []}), \
             patch.object(bili, '_replies') as replies_api, \
             patch.object(bili, '_ats', return_value={'items': [row]}) as ats_api, \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'mock-job'}) as inbound:
            bili.execute('poll', {'account': 'me'}, state, ctx)
        replies_api.assert_not_called()
        ats_api.assert_called_once()
        inbound.assert_called_once_with('bili', 'me', 'comment:123:555', row, delivery='remind')
        self.assertEqual(state['cursors']['me:at'], 101)
        self.assertNotIn('me', state['pollProgress'])


class BiliDeliveryRulesTests(IsolatedPollHome):
    def setUp(self):
        super().setUp()
        home = bili.c.home()
        record_dir = home / 'states' / 'chat-bili-me'
        record_dir.mkdir(parents=True)
        (record_dir / 'record.json').write_text(json.dumps({
            'id': 'chat-bili-me',
            'kind': 'chat',
            'channel': 'bili',
            'account': 'me',
            'created_at': 1,
        }), encoding='utf-8')
        folder = home / 'agents/chat-bili-me'
        folder.mkdir(parents=True)
        self.rule_path = folder / 'delivery.md'
        self.rule_path.write_text(delivery_md({}), encoding='utf-8')

    def reply_row(self):
        return {
            'id': 101,
            'reply_time': 20,
            'user': {'mid': '5', 'nickname': 'someone'},
            'item': {'business_id': 1, 'subject_id': 123, 'root_id': 50, 'source_id': 101},
        }

    def poll_reply(self, state, row, followed):
        ctx = SimpleNamespace(config={'accounts': {'me': {}}})
        with patch.object(bili.c, 'load_state', return_value=state), \
             patch.object(bili, '_save_poll_state'), \
             patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value=set(followed)), \
             patch.object(bili, 'api', return_value={'session_list': []}), \
             patch.object(bili, '_replies', return_value={'items': [row]}), \
             patch.object(bili, '_ats', return_value={'items': []}), \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'mock-job'}) as inbound:
            result = bili.execute('poll', {'account': 'me'}, state, ctx)
        return result, inbound

    def test_sender_rule_overrides_followed_and_unfollowed_defaults(self):
        row = self.reply_row()
        for followed, rules, expected in [
            ({'5'}, {'comment:123:50:101': {'5': 'queue'}}, 'queue'),
            ({'5'}, {'comment:123:50:101': {'5': 'steer'}}, 'steer'),
            (set(), {'comment:123:50:101': {'5': 'remind'}}, 'remind'),
        ]:
            with self.subTest(expected=expected):
                self.rule_path.write_text(delivery_md(rules), encoding='utf-8')
                state = copy.deepcopy(bili.SEED)
                state['cursors']['me:replies'] = 100
                result, inbound = self.poll_reply(state, row, followed)
                self.assertEqual(len(result['received']), 1)
                inbound.assert_called_once_with(
                    'bili', 'me', 'comment:123:50:101', row, delivery=expected)
                self.assertEqual(state['inbox'][0]['sender'], '5')
                self.assertEqual(state['cursors']['me:replies'], 101)
        records = self.archived_records()
        self.assertEqual([record['delivery'] for record in records], ['queue', 'steer', 'remind'])
        for record in records:
            self.assertEqual(record['id'], '101')
            self.assertEqual(record['peer'], 'comment:123:50:101')
            self.assertEqual(record['sender'], '5')
            self.assertEqual(record['scope'], 'comment')
            self.assertEqual(record['raw'], row)

    def test_none_rule_drops_event_without_inbox_or_wakeup(self):
        self.rule_path.write_text(
            delivery_md({'comment:123:50:101': {'5': 'none'}}), encoding='utf-8')
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:replies'] = 100
        row = self.reply_row()
        result, inbound = self.poll_reply(state, row, {'5'})
        inbound.assert_not_called()
        self.assertEqual(result['received'], [])
        self.assertEqual(state['inbox'], [])
        self.assertEqual(state['cursors']['me:replies'], 101)
        self.assertFalse(state.get('pollInFlight', {}).get('me'))
        records = self.archived_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['delivery'], 'none')
        self.assertEqual(records[0]['raw'], row)

    def test_private_message_poll_archives_none_and_delivered(self):
        ctx = SimpleNamespace(config={'accounts': {'me': {}}})
        state = copy.deepcopy(bili.SEED)
        state['cursors']['me:431369758'] = 10
        row_none = {'msg_seqno': 11, 'msg_key': 'dm-none', 'sender_uid': '5', 'content': '{"content":"a"}'}
        row_ok = {'msg_seqno': 12, 'msg_key': 'dm-ok', 'sender_uid': '5', 'content': '{"content":"b"}'}

        def poll(rules, batch):
            self.rule_path.write_text(delivery_md(rules), encoding='utf-8')
            with patch.object(bili.c, 'load_state', return_value=state), \
                 patch.object(bili, '_save_poll_state'), \
                 patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
                 patch.object(bili, '_followings_ids', return_value={'5'}), \
                 patch.object(bili, 'api', return_value={'session_list': [{'talker_id': 431369758}]}), \
                 patch.object(bili, '_messages', return_value={'messages': batch}), \
                 patch.object(bili, '_replies', return_value={'items': []}), \
                 patch.object(bili, '_ats', return_value={'items': []}), \
                 patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'mock-job'}) as inbound:
                result = bili.execute('poll', {'account': 'me'}, state, ctx)
            return result, inbound

        result, inbound = poll({'431369758': {'5': 'none'}}, [row_none])
        self.assertEqual(result['received'], [])
        inbound.assert_not_called()
        result, inbound = poll({}, [row_none, row_ok])
        self.assertEqual(result['received'], [{'id': 'mock-job'}])
        inbound.assert_called_once_with(
            'bili', 'me', '431369758', row_ok, delivery='remind', description='b'
        )
        records = self.archived_records()
        self.assertEqual([(record['id'], record['delivery'], record['scope']) for record in records],
                         [('dm-none', 'none', 'user'), ('dm-ok', 'remind', 'user')])
        self.assertEqual([record['raw'] for record in records], [row_none, row_ok])

    def archived_records(self):
        path = bili.c.home() / 'states/chat-bili-me/messages.jsonl'
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]

    def test_receive_operation_uses_rule_then_followed_default(self):
        ctx = SimpleNamespace(
            config={'accounts': {'me': {'apiURL': 'https://api.invalid'}}},
            agent={'channel': 'bili', 'account': 'me'},
            turn=None,
        )
        raw = {'msg_key': 'evt-1', 'talker_id': '431369758', 'sender_uid': '5'}
        self.rule_path.write_text(
            delivery_md({'431369758': {'5': 'queue'}}), encoding='utf-8')
        with patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value={'5'}), \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'turn-1'}) as route:
            self.assertEqual(
                bili.execute('receive', {'event': raw}, {}, ctx),
                {'id': 'turn-1'},
            )
        route.assert_called_once_with('bili', 'me', '431369758', raw, delivery='queue')
        self.rule_path.write_text(delivery_md({}), encoding='utf-8')
        raw2 = {**raw, 'msg_key': 'evt-2'}
        with patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value={'5'}), \
             patch.object(bili.c, 'ensure_chat_receive', return_value={'id': 'turn-2'}) as route:
            self.assertEqual(
                bili.execute('receive', {'event': raw2}, {}, ctx),
                {'id': 'turn-2'},
            )
        route.assert_called_once_with('bili', 'me', '431369758', raw2, delivery='remind')
        self.rule_path.write_text(
            delivery_md({'431369758': {'5': 'none'}}), encoding='utf-8')
        raw3 = {**raw, 'msg_key': 'evt-3'}
        with patch.object(bili, 'credentials', return_value={'dedeuserid': '999'}), \
             patch.object(bili, '_followings_ids', return_value={'5'}), \
             patch.object(bili.c, 'ensure_chat_receive') as route:
            self.assertEqual(
                bili.execute('receive', {'event': raw3}, {}, ctx),
                {'ignored': True},
            )
        route.assert_not_called()
        records = self.archived_records()
        self.assertEqual([(record['id'], record['delivery']) for record in records],
                         [('evt-1', 'queue'), ('evt-2', 'remind'), ('evt-3', 'none')])
        self.assertEqual([record['raw'] for record in records], [raw, raw2, raw3])


class BiliFollowingsTests(IsolatedPollHome):
    def setUp(self):
        super().setUp()
        record_dir = bili.c.home() / 'states' / 'chat-bili-me'
        record_dir.mkdir(parents=True)
        (record_dir / 'record.json').write_text(json.dumps({
            'id': 'chat-bili-me',
            'kind': 'chat',
            'channel': 'bili',
            'account': 'me',
            'created_at': 1,
        }), encoding='utf-8')

    def cache_path(self):
        path = bili.followings_path('me')
        self.assertIsNotNone(path)
        return path

    def write_cache(self, ids, fetched_at, attempted_at=0, refresh=None, uid='999'):
        path = self.cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        value = {
            'version': 1,
            'account': 'me',
            'uid': uid,
            'fetchedAt': fetched_at,
            'attemptedAt': attempted_at,
            'ids': list(ids),
        }
        if refresh is not None:
            value['refresh'] = refresh
        path.write_text(json.dumps(value), encoding='utf-8')
        return path

    def test_fresh_cache_skips_remote_fetch(self):
        now = 100_000_000
        self.assertEqual(
            self.cache_path(),
            bili.c.home() / 'states' / 'chat-bili-me' / 'followings.json',
        )
        self.write_cache(['5', '7'], now - 1000, now - 1000)
        with patch.object(bili, '_fetch_followings_page',
                          side_effect=AssertionError('must not fetch')) as fetch:
            ids = bili._followings_ids(
                'me', {'apiURL': 'https://api.invalid'}, {'dedeuserid': '999'}, now)
        self.assertEqual(ids, {'5', '7'})
        fetch.assert_not_called()

    def test_refreshes_after_one_day_and_paginates_with_checkpoint(self):
        now = 100_000_000
        stale = now - bili.FOLLOWINGS_TTL_MS
        self.write_cache(['5'], stale, stale)
        pages = {
            1: {'list': [{'mid': i} for i in range(1, 51)], 'total': 51},
            2: {'list': [{'mid': 51}], 'total': 51},
        }
        calls = []

        def fetch(config, credential, uid, page):
            calls.append((config.get('apiURL'), uid, page))
            return pages[page]

        with patch.object(bili, '_fetch_followings_page', side_effect=fetch):
            ids = bili._followings_ids(
                'me', {'apiURL': 'https://api.example'}, {'dedeuserid': '999'}, now)
        self.assertEqual(
            calls,
            [('https://api.example', '999', 1), ('https://api.example', '999', 2)],
        )
        self.assertEqual(len(ids), 51)
        self.assertIn('51', ids)
        path = self.cache_path()
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(saved['fetchedAt'], now)
        self.assertEqual(saved['attemptedAt'], now)
        self.assertNotIn('refresh', saved)
        self.assertEqual(len(saved['ids']), 51)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with patch.object(bili, '_fetch_followings_page',
                          side_effect=AssertionError('fresh cache must be reused')):
            self.assertEqual(
                bili._followings_ids(
                    'me', {}, {'dedeuserid': '999'}, now + bili.FOLLOWINGS_TTL_MS - 1),
                ids,
            )

    def test_failed_refresh_keeps_previous_cache_and_retries_hourly(self):
        now = 100_000_000
        stale = now - bili.FOLLOWINGS_TTL_MS - 1
        self.write_cache(['5'], stale, stale)
        err = io.StringIO()
        with patch.object(bili, '_fetch_followings_page', side_effect=RuntimeError('offline')), \
             contextlib.redirect_stderr(err):
            ids = bili._followings_ids('me', {}, {'dedeuserid': '999'}, now)
        self.assertEqual(ids, {'5'})
        self.assertIn('offline', err.getvalue())
        saved = json.loads(self.cache_path().read_text(encoding='utf-8'))
        self.assertEqual(saved['fetchedAt'], stale)
        self.assertEqual(saved['attemptedAt'], now)
        self.assertEqual(saved['ids'], ['5'])
        with patch.object(bili, '_fetch_followings_page',
                          side_effect=AssertionError('throttled')):
            self.assertEqual(
                bili._followings_ids('me', {}, {'dedeuserid': '999'}, now + 1000),
                {'5'},
            )
        with patch.object(
            bili, '_fetch_followings_page',
            return_value={'list': [{'mid': 9}], 'total': 1},
        ) as retry:
            self.assertEqual(
                bili._followings_ids(
                    'me', {}, {'dedeuserid': '999'}, now + bili.FOLLOWINGS_RETRY_MS),
                {'9'},
            )
        retry.assert_called_once()

    def test_partial_pagination_resumes_after_failure(self):
        now = 100_000_000
        page1 = {'list': [{'mid': i} for i in range(1, 51)], 'total': 60}
        with patch.object(
            bili, '_fetch_followings_page',
            side_effect=[page1, RuntimeError('boom')],
        ), contextlib.redirect_stderr(io.StringIO()):
            ids = bili._followings_ids('me', {}, {'dedeuserid': '999'}, now)
        self.assertEqual(ids, set())
        saved = json.loads(self.cache_path().read_text(encoding='utf-8'))
        self.assertEqual(saved['refresh']['pn'], 2)
        self.assertEqual(len(saved['refresh']['ids']), 50)
        later = now + bili.FOLLOWINGS_RETRY_MS
        page2 = {'list': [{'mid': i} for i in range(51, 61)], 'total': 60}
        with patch.object(bili, '_fetch_followings_page', return_value=page2) as fetch:
            ids2 = bili._followings_ids('me', {}, {'dedeuserid': '999'}, later)
        self.assertEqual(fetch.call_args.args[3], 2)
        self.assertEqual(len(ids2), 60)
        self.assertIn('60', ids2)
        saved2 = json.loads(self.cache_path().read_text(encoding='utf-8'))
        self.assertEqual(saved2['fetchedAt'], later)
        self.assertNotIn('refresh', saved2)

    def test_deadline_defers_remote_refresh_without_losing_cache(self):
        now = 100_000_000
        stale = now - bili.FOLLOWINGS_TTL_MS - 1
        self.write_cache(['5'], stale, stale)
        with patch.object(bili, '_fetch_followings_page',
                          side_effect=AssertionError('no budget')):
            ids = bili._followings_ids(
                'me',
                {'_requestTimeoutS': 1},
                {'dedeuserid': '999'},
                now,
                deadline=bili.time.monotonic(),
            )
        self.assertEqual(ids, {'5'})

    def test_no_bound_chat_defaults_to_empty_without_remote_fetch(self):
        with patch.object(bili.delivery, 'chat_folder', return_value=None), \
             patch.object(bili, '_fetch_followings_page',
                          side_effect=AssertionError('must not fetch')):
            self.assertIsNone(bili.followings_path('me'))
            self.assertEqual(
                bili._followings_ids('me', {}, {'dedeuserid': '999'}, 100_000_000),
                set(),
            )

    def test_refreshes_against_configured_api_url_and_headers(self):
        credential = {
            'sessdata': 'sess',
            'bili_jct': 'csrf',
            'buvid3': 'b3',
            'dedeuserid': '999',
        }
        with patch.object(
            bili.c, 'http_json',
            return_value={'code': 0, 'data': {'list': [{'mid': 42}], 'total': 1}},
        ) as http:
            data = bili._fetch_followings_page(
                {'apiURL': 'https://api.example'}, credential, '999', 1)
        self.assertEqual(data['total'], 1)
        url = http.call_args.args[0]
        self.assertTrue(url.startswith('https://api.example/x/relation/followings?'))
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual(query['vmid'], '999')
        self.assertEqual(query['pn'], '1')
        self.assertEqual(query['ps'], str(bili.FOLLOWINGS_PAGE_SIZE))
        self.assertIn('SESSDATA=sess', http.call_args.kwargs['headers']['cookie'])


class BiliChatFilesTests(unittest.TestCase):
    def test_bili_chat_seeds_delivery_list(self):
        from multi_freehand.runtime import config as runtime_config
        from multi_freehand.runtime import plugins as runtime_plugins
        from multi_freehand.runtime.router import Router

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        env = patch.dict(os.environ, {'MULTI_FREEHAND_HOME': str(home)})
        env.start()
        self.addCleanup(env.stop)
        runtime_plugins.install_bin_shims(home)
        router = Router(home)
        self.addCleanup(router.close)
        with patch.object(runtime_plugins, 'account_info', return_value=None):
            chat = router.create_chat('bili', 'me')
        path = runtime_config.agent_file(home, chat['id']).parent / 'delivery.md'
        self.assertIn('| peer | sender | mode |', path.read_text(encoding='utf-8'))
        self.assertEqual(
            bili.followings_path('me'),
            (runtime_config.state_dir(home, chat['id']) / 'followings.json').resolve(),
        )


class BiliBudgetedProgressTests(unittest.TestCase):
    def setUp(self):
        self.state = copy.deepcopy(bili.SEED)
        self.state['cursors']['me:123'] = 1
        self.config = {'poll': {'enabled': True, 'requestTimeoutS': 20}}
        self.clock = [0.0]
        self.saved = []
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(bili.time, 'monotonic', side_effect=lambda: self.clock[0]))
        self.stack.enter_context(patch.object(bili, 'credentials', return_value={
            'sessdata': 'mock-session', 'dedeuserid': '999'}))
        self.stack.enter_context(patch.object(bili, '_save_poll_state',
            side_effect=lambda state, *_, **__: self.saved.append(copy.deepcopy(state))))
        self.stack.enter_context(patch.object(bili, '_followings_ids', return_value={'123'}))
        self.stack.enter_context(patch.object(bili, '_replies', return_value={'items': []}))
        self.stack.enter_context(patch.object(bili, '_ats', return_value={'items': []}))
        self.inbound = self.stack.enter_context(patch.object(bili.c, 'ensure_chat_receive',
            return_value={'id': 'mock-job'}))

    def session(self, peer=123, latest=2):
        return {'talker_id': peer, 'last_msg': {'msg_seqno': latest}, 'unread_count': 1}

    def row(self, seq, sender=123):
        return {'msg_seqno': seq, 'msg_key': f'mock-{seq}', 'sender_uid': sender,
                'content': '{"content":"offline mock"}'}

    def call(self):
        return bili._poll_account('me', self.config, self.state, 100000, 24)

    def test_skips_five_unchanged_sessions_and_new_history_baseline(self):
        sessions = [self.session(latest=1)] + [self.session(peer=200+i, latest=5) for i in range(5)]
        for peer in range(200, 204):
            self.state['cursors'][f'me:{peer}'] = 5
        with patch.object(bili, 'api', return_value={'session_list': sessions}), \
             patch.object(bili, '_messages') as messages:
            self.assertTrue(self.call())
        messages.assert_not_called()
        self.inbound.assert_not_called()
        self.assertEqual(self.state['cursors']['me:204'], 5)
        self.assertEqual(self.state['cursors']['me:lastPoll'], 100000)

    def test_slow_sessions_save_pending_and_next_tick_skips_sessions_get(self):
        def sessions(*args):
            self.clock[0] += 12.5
            return {'session_list': [self.session()]}
        with patch.object(bili, 'api', side_effect=sessions), \
             patch.object(bili, '_messages') as messages:
            self.assertFalse(self.call())
        messages.assert_not_called()
        self.assertNotIn('me:lastPoll', self.state['cursors'])
        self.assertEqual(len(self.state['pollProgress']['me']['pending']), 1)
        self.assertNotIn('mock-session', json.dumps(self.state))
        self.clock[0] = 0
        def message(*args):
            self.clock[0] += 18.7
            return {'messages': [self.row(2)]}
        with patch.object(bili, 'api') as sessions, patch.object(bili, '_messages', side_effect=message):
            self.assertFalse(self.call())
        sessions.assert_not_called()
        self.inbound.assert_called_once()
        self.assertEqual(self.state['cursors']['me:123'], 2)
        self.assertTrue(any(s['cursors'].get('me:123') == 2 and s['inbox'] for s in self.saved))
        self.clock[0] = 0
        with patch.object(bili, 'api') as sessions, patch.object(bili, '_messages') as messages:
            self.assertTrue(self.call())
        sessions.assert_not_called()
        messages.assert_not_called()
        self.assertTrue(any('me:lastPoll' in s['cursors'] for s in self.saved))

    def test_pagination_crosses_ticks_before_delivery_and_preserves_order(self):
        def first_page(*args):
            self.clock[0] += 20
            return {'messages': [self.row(5), self.row(4)], 'has_more': True}
        with patch.object(bili, 'api', return_value={'session_list': [self.session(latest=5)]}), \
             patch.object(bili, '_messages', side_effect=first_page):
            self.assertFalse(self.call())
        self.inbound.assert_not_called()
        self.assertEqual(self.state['cursors']['me:123'], 1)
        self.clock[0] = 0
        with patch.object(bili, 'api') as sessions, patch.object(bili, '_messages',
            return_value={'messages': [self.row(3), self.row(2), self.row(1)]}) as messages:
            self.assertTrue(self.call())
        sessions.assert_not_called()
        self.assertEqual(messages.call_args.args[3], 4)
        self.assertEqual([c.args[3]['msg_seqno'] for c in self.inbound.call_args_list], [2, 3, 4, 5])
        self.assertEqual(self.state['cursors']['me:123'], 5)

    def test_successful_event_survives_later_session_api_failure_and_is_not_replayed(self):
        self.state['cursors']['me:456'] = 1
        with patch.object(bili, 'api', return_value={'session_list': [self.session(), self.session(456)]}), \
             patch.object(bili, '_messages', side_effect=[{'messages': [self.row(2)]}, RuntimeError('GET failed')]):
            with self.assertRaisesRegex(RuntimeError, 'GET failed'):
                self.call()
        self.assertEqual(self.state['cursors']['me:123'], 2)
        self.assertEqual(len(self.state['inbox']), 1)
        self.assertEqual(self.state['pollProgress']['me']['pending'][0]['peer'], '456')
        self.inbound.reset_mock()
        with patch.object(bili, 'api') as sessions, patch.object(bili, '_messages', return_value={'messages': []}):
            self.assertTrue(self.call())
        sessions.assert_not_called()
        self.inbound.assert_not_called()

    def test_uncertain_inbound_is_held_instead_of_replayed(self):
        self.inbound.side_effect = [{'id': 'mock-job'}, RuntimeError('RPC timed out')]
        with patch.object(bili, 'api', return_value={'session_list': [self.session(latest=3)]}), \
             patch.object(bili, '_messages', return_value={'messages': [self.row(3), self.row(2)]}):
            with self.assertRaisesRegex(RuntimeError, 'RPC timed out'):
                self.call()
        self.assertEqual(self.state['cursors']['me:123'], 2)
        self.assertEqual(self.state['pollInFlight']['me']['seqno'], 3)
        count = self.inbound.call_count
        with self.assertRaisesRegex(RuntimeError, 'held to avoid duplicate'):
            self.call()
        self.assertEqual(self.inbound.call_count, count)

    def test_received_rows_checkpoint_before_budget_deferral(self):
        def received(*args, **kwargs):
            self.clock[0] += 22
            return {'id': 'mock-job'}
        self.inbound.side_effect = received
        with patch.object(bili, 'api', return_value={'session_list': [self.session(latest=3)]}), \
             patch.object(bili, '_messages', return_value={'messages': [self.row(3), self.row(2)]}):
            self.assertFalse(self.call())
        self.assertEqual(self.state['cursors']['me:123'], 2)
        self.assertEqual([r['msg_seqno'] for r in self.state['pollProgress']['me']['pending'][0]['rows']], [3])
        self.assertFalse(self.state.get('pollInFlight', {}).get('me'))


class BiliRequestWallClockTests(unittest.TestCase):
    def test_daemon_request_does_not_block_caller_past_wall_clock_timeout(self):
        start = time.monotonic()
        with self.assertRaises(bili.PollRequestTimeout):
            bili._bounded_call(lambda: time.sleep(1), 0.03)
        self.assertLess(time.monotonic() - start, 0.3)

    def test_real_subprocess_exits_without_join_and_resumes_checkpoint(self):
        with tempfile.TemporaryDirectory() as home:
            directory = Path(home) / 'states/plugins/bili'
            directory.mkdir(parents=True)
            credential = Path(home) / 'states/plugins/bili/accounts/me.json'
            credential.parent.mkdir(parents=True)
            credential.write_text(json.dumps({'sessdata': 'offline-mock', 'dedeuserid': '999'}))
            (directory / 'config.json').write_text(json.dumps({'accounts': {'me': {
                'poll': {'enabled': True, 'requestTimeoutS': 1}}}}))
            state = copy.deepcopy(bili.SEED)
            state['cursors']['me:123'] = 1
            (directory / 'state.json').write_text(json.dumps(state))
            script = """
import importlib.util, json, sys, time
spec = importlib.util.spec_from_file_location('offline_bili', sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
def fake_http(url, **kwargs):
    if 'get_sessions' in url:
        if sys.argv[2] == 'resume': raise AssertionError('must resume without another sessions GET')
        return {'data': {'session_list': [{'talker_id':123,'last_msg':{'msg_seqno':2}}]}}
    if sys.argv[2] == 'timeout': time.sleep(8)
    return {'data': {'messages': [{'msg_seqno':2,'msg_key':'offline-2','sender_uid':123,'content':'offline'}]}}
m.c.http_json = fake_http
m.c.ensure_chat_receive = lambda *args, **kwargs: {'id':'offline-job'}
m._followings_ids = lambda *args, **kwargs: set()
cfg = {'poll': {'enabled': True, 'requestTimeoutS': 1}}
state = m.c.load_state(m.PDIR, m.SEED)
try:
    ok = m._poll_account('me', cfg, state, 100000, time.monotonic() + 4)
    print(json.dumps({'ok': ok}))
except Exception as exc:
    print(json.dumps({'error': type(exc).__name__}))
    raise SystemExit(1)
"""
            env = {**os.environ, 'MULTI_FREEHAND_HOME': home}
            command = [sys.executable, '-c', script,
                       str(REPO / 'plugins/channel/bili/runtime.py'), 'timeout']
            start = time.monotonic()
            first = subprocess.run(command, env=env, capture_output=True, text=True, timeout=3)
            self.assertLess(time.monotonic() - start, 2.5)
            self.assertEqual(first.returncode, 1)
            self.assertEqual(json.loads(first.stdout), {'error': 'PollRequestTimeout'})
            after = json.loads((directory / 'state.json').read_text())
            self.assertEqual(after['cursors']['me:123'], 1)
            self.assertEqual(len(after['pollProgress']['me']['pending']), 1)
            command[command.index('timeout')] = 'resume'
            second = subprocess.run(command, env=env, capture_output=True, text=True, timeout=3)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(json.loads(second.stdout), {'ok': True})
            after = json.loads((directory / 'state.json').read_text())
            self.assertEqual(after['cursors']['me:123'], 2)
            self.assertEqual(len(after['inbox']), 1)
            self.assertFalse(after['pollProgress'])
            self.assertEqual(after['cursors']['me:lastPoll'], 100000)
            self.assertEqual((directory / 'state.json').stat().st_mode & 0o777, 0o600)



class BiliStateMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.env = patch.dict(os.environ, {'MULTI_FREEHAND_HOME': str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = self.home / 'states/plugins/bili/state.json'
        self.base = copy.deepcopy(bili.SEED)
        self.base['cursors']['me:123'] = 1
        self.base['pollProgress'] = {'me': {'pending': [{'peer': '123'}]}, 'other': {'pending': []}}
        self.base['pollInFlight'] = {'me': {'id': 'old-marker'}}
        bili.c.save_state(bili.PDIR, self.base)

    def disk(self):
        return json.loads(self.path.read_text())

    def poll_completed(self):
        state = copy.deepcopy(self.base)
        state['cursors']['me:123'] = 10
        state['inbox'].append({'account': 'me', 'id': 'new-inbound'})
        state['pollProgress'].pop('me')
        state['pollInFlight'].pop('me')
        return state

    def send_stale(self):
        state = copy.deepcopy(self.base)
        state['outbox'].append({'account': 'me', 'messageId': 'new-receipt', 'sent': True})
        return state

    def assert_both_retained(self):
        state = self.disk()
        self.assertEqual(state['cursors']['me:123'], 10)
        self.assertEqual([r['id'] for r in state['inbox']], ['new-inbound'])
        self.assertEqual([r['messageId'] for r in state['outbox']], ['new-receipt'])
        self.assertNotIn('me', state['pollProgress'])
        self.assertNotIn('me', state['pollInFlight'])
        self.assertIn('other', state['pollProgress'])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.path.with_name('.state.lock').exists())

    def test_poll_after_send_preserves_new_receipt_and_deletes_owned_progress(self):
        stale_poll = self.poll_completed()
        bili._save_bili_state(self.send_stale(), owner='domain')
        bili._save_poll_state(stale_poll, 'me')
        self.assert_both_retained()

    def test_send_after_poll_preserves_new_cursor_inbox_and_cleared_fields(self):
        stale_send = self.send_stale()
        bili._save_poll_state(self.poll_completed(), 'me')
        bili._save_bili_state(stale_send, owner='domain')
        self.assert_both_retained()

    def test_poll_changes_only_its_account_progress_and_held_marker(self):
        latest = self.disk()
        latest['pollProgress']['other'] = {'pending': [{'peer': '456', 'begin': 7}]}
        latest['pollInFlight']['other'] = {'id': 'other-uncertain'}
        bili.c.save_state(bili.PDIR, latest)
        bili._save_poll_state(self.poll_completed(), 'me')
        result = self.disk()
        self.assertEqual(result['pollProgress']['other'], latest['pollProgress']['other'])
        self.assertEqual(result['pollInFlight'], {'other': {'id': 'other-uncertain'}})

    def test_receive_merges_native_metadata_without_resurrecting_poll_work(self):
        bili._save_poll_state(self.poll_completed(), 'me')
        received = copy.deepcopy(self.base)
        received['inbox'].append({'account': 'me', 'id': 'external-event', 'turn': 'native-job'})
        received['conversations']['me:123'] = {'account': 'me', 'target': '123', 'lastAt': 1234}
        bili._save_bili_state(received, owner='domain')
        result = self.disk()
        self.assertEqual({r['id'] for r in result['inbox']}, {'new-inbound', 'external-event'})
        self.assertEqual(result['conversations']['me:123']['lastAt'], 1234)
        self.assertEqual(result['cursors']['me:123'], 10)
        self.assertNotIn('me', result['pollProgress'])

    def test_duplicate_and_unknown_receipts_are_merged_by_identity_not_text(self):
        latest = copy.deepcopy(bili.SEED)
        latest['outbox'] = [{'account': 'me', 'messageId': 'id-1', 'sent': True},
                            {'account': 'me', 'target': '123', 'text': 'same', 'at': 1, 'sent': 'unknown'}]
        candidate = copy.deepcopy(latest)
        candidate['outbox'].append({'account': 'me', 'target': '123', 'text': 'same', 'at': 2, 'sent': 'unknown'})
        merged = bili._merge_bili_state(latest, candidate, owner='domain')
        self.assertEqual(len(merged['outbox']), 3)
        self.assertEqual([r.get('at') for r in merged['outbox']], [None, 1, 2])

    def test_cursor_and_conversation_metadata_do_not_regress(self):
        latest = copy.deepcopy(bili.SEED)
        latest['cursors'] = {'me:123': 10, 'me:lastPoll': 10000}
        latest['conversations'] = {'me:123': {'lastAt': 500, 'sender': 'new'}}
        candidate = copy.deepcopy(bili.SEED)
        candidate['cursors'] = {'me:123': 1, 'me:lastPoll': 100}
        candidate['conversations'] = {'me:123': {'lastAt': 200, 'sender': 'old'}}
        merged = bili._merge_bili_state(latest, candidate, owner='domain')
        self.assertEqual(merged['cursors'], latest['cursors'])
        self.assertEqual(merged['conversations'], latest['conversations'])

    def test_write_guards_merge_keeps_newest_pause_and_timestamp(self):
        latest = copy.deepcopy(bili.SEED)
        latest['writeGuards'] = {'me': {'lastCommentAt': 100, 'pauseUntil': 500, 'pauseReason': 'old'}}
        candidate = copy.deepcopy(bili.SEED)
        candidate['writeGuards'] = {'me': {'lastCommentAt': 200, 'pauseUntil': 400, 'pauseReason': 'new'}}
        merged = bili._merge_bili_state(latest, candidate, owner='domain')
        self.assertEqual(merged['writeGuards']['me']['lastCommentAt'], 200)
        self.assertEqual(merged['writeGuards']['me']['pauseUntil'], 500)
        self.assertEqual(merged['writeGuards']['me']['pauseReason'], 'old')

    def test_unknown_latest_fields_survive_stale_poll_and_domain_snapshots(self):
        latest = self.disk()
        latest['futureExtension'] = {'value': 'current', 'extra': [1, 2]}
        latest['pollProgress']['other']['opaque'] = {'keep': True}
        bili.c.save_state(bili.PDIR, latest)
        stale = self.poll_completed()
        stale['futureExtension'] = {'value': 'stale'}
        bili._save_poll_state(stale, 'me')
        bili._save_bili_state(self.send_stale(), owner='domain')
        result = self.disk()
        self.assertEqual(result['futureExtension'], latest['futureExtension'])
        self.assertEqual(result['pollProgress']['other']['opaque'], {'keep': True})

    def test_two_real_writer_processes_do_not_lose_events_or_receipts(self):
        # Neither child performs platform/runtime requests; only local locked save calls.
        script = """
import copy, importlib.util, os, pathlib, sys, time
spec=importlib.util.spec_from_file_location('merge_test',sys.argv[1])
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
role=sys.argv[2]; home=pathlib.Path(os.environ['MULTI_FREEHAND_HOME'])
s=copy.deepcopy(m.SEED)
(home/(role+'.ready')).touch()
end=time.monotonic()+3
while not all((home/(r+'.ready')).exists() for r in ('poll','send')):
    if time.monotonic()>end: raise RuntimeError('barrier timeout')
    time.sleep(.005)
for i in range(1,26):
    if role=='poll':
        s['inbox'].append({'account':'me','id':'in-'+str(i)})
        s['cursors']['me:123']=i
        s['pollProgress']={'me':{'pending':[]}} if i<25 else {}
        s['pollInFlight']={'me':{'id':'temporary'}} if i<25 else {}
        m._save_poll_state(s,'me')
    else:
        s['outbox'].append({'account':'me','messageId':'out-'+str(i),'sent':True})
        m._save_bili_state(s,owner='domain')
"""
        # Remove setup records to make final counts exact.
        bili.c.save_state(bili.PDIR, bili.SEED)
        command = [sys.executable, '-c', script, str(REPO / 'plugins/channel/bili/runtime.py')]
        first = subprocess.Popen(command + ['poll'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        second = subprocess.Popen(command + ['send'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for child in (first, second):
            stdout, stderr = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, stderr)
            self.assertEqual(stdout, '')
        result = self.disk()
        self.assertEqual(len(result['inbox']), 25)
        self.assertEqual(len(result['outbox']), 25)
        self.assertEqual(result['cursors']['me:123'], 25)
        self.assertFalse(result['pollProgress'])
        self.assertFalse(result['pollInFlight'])


class BiliOutboundIdentityTests(unittest.TestCase):
    def test_chat_send_uses_me_credential_file_and_native_api(self):
        config = {'baseURL': 'https://api.invalid'}
        ctx = SimpleNamespace(config={'accounts': {'me': config}},
                              agent={'channel': 'bili', 'account': 'me'}, turn=None)
        credential = {'sessdata': 'mock-session', 'bili_jct': 'mock-csrf', 'dedeuserid': '999'}
        state = copy.deepcopy(bili.SEED)
        with patch.object(bili, 'credentials', return_value=credential) as credentials, \
             patch.object(bili, 'api', return_value={'msg_key': 'mock-id'}) as api:
            result = bili.execute('send', {'target': '123', 'text': 'offline mock'}, state, ctx)
        credentials.assert_called_once_with('me')
        self.assertTrue(result['sent'])
        self.assertEqual(api.call_args.args[2], '/web_im/v1/web_im/send_msg')
        self.assertEqual(api.call_args.args[3]['msg[sender_uid]'], '999')
        self.assertEqual(api.call_args.args[3]['csrf'], 'mock-csrf')

    def test_explicit_account_send_selects_me_not_default(self):
        config = {'baseURL': 'https://api.invalid'}
        ctx = SimpleNamespace(
            config={'accounts': {'me': config}},
            agent={'kind': 'chat', 'channel': 'bili', 'account': 'default'},
            turn=None,
        )
        with patch.object(bili, '_send', return_value={'sent': True}) as send:
            bili.execute('send', {'account': 'me', 'target': '123', 'text': 'offline mock'},
                         copy.deepcopy(bili.SEED), ctx)
        self.assertEqual(send.call_args.args[:2], ('me', config))

    def test_image_send_uses_image_msg_type_and_content(self):
        config = {'baseURL': 'https://api.invalid'}
        ctx = SimpleNamespace(config={'accounts': {'me': config}},
                              agent={'channel': 'bili', 'account': 'me'}, turn=None)
        credential = {'sessdata': 'mock-session', 'bili_jct': 'mock-csrf', 'dedeuserid': '999'}
        state = copy.deepcopy(bili.SEED)
        with patch.object(bili, 'credentials', return_value=credential), \
             patch.object(bili, 'api', return_value={'msg_key': 'mock-img'}) as api:
            result = bili.execute(
                'send',
                {'target': '123', 'image': 'https://message.biliimg.com/a.jpg', 'width': 300, 'height': 200},
                state,
                ctx,
            )
        self.assertTrue(result['sent'])
        form = api.call_args.args[3]
        self.assertEqual(form['msg[msg_type]'], '2')
        self.assertEqual(
            json.loads(form['msg[content]']),
            {'url': 'https://message.biliimg.com/a.jpg', 'width': 300, 'height': 200},
        )
        self.assertEqual(form['msg[sender_uid]'], '999')
        with patch.object(bili, 'credentials', return_value=credential), \
             patch.object(bili, 'api', side_effect=[{'msg_key': 'text-key'}, {'msg_key': 'img-key'}]) as api:
            combined = bili.execute(
                'send',
                {'target': '123', 'text': 'hi', 'image': 'https://message.biliimg.com/a.jpg'},
                copy.deepcopy(bili.SEED),
                ctx,
            )
        self.assertTrue(combined['sent'])
        self.assertEqual(combined['messageIds'], ['text-key', 'img-key'])
        self.assertEqual(len(combined['parts']), 2)
        self.assertEqual([call.args[3]['msg[msg_type]'] for call in api.call_args_list], ['1', '2'])
        with self.assertRaisesRegex(ValueError, 'at least one content field'):
            bili.execute('send', {'target': '123'}, copy.deepcopy(bili.SEED), ctx)


class BiliCommentOutboundTests(unittest.TestCase):
    def ctx(self):
        return SimpleNamespace(
            config={'accounts': {'me': {'apiURL': 'https://api.invalid'}}},
            agent={'channel': 'bili', 'account': 'me'},
            turn=None,
        )

    def credential(self):
        return {'sessdata': 'mock-session', 'bili_jct': 'mock-csrf', 'dedeuserid': '999'}

    def test_comment_targets_map_to_comment_send_parameters(self):
        state = copy.deepcopy(bili.SEED)
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={'messageId': '777', 'rpid': 777}) as send:
            result = bili.execute(
                'send',
                {'target': 'comment:BV1xx411c7mD:123:456', 'text': 'hello'},
                state,
                self.ctx(),
            )
        self.assertTrue(result['sent'])
        self.assertEqual(result['messageId'], '777')
        self.assertEqual(send.call_args.args[2], {'type': 1, 'resource': 'BV1xx411c7mD', 'root': 123, 'parent': 456})
        self.assertEqual(send.call_args.args[3], 'hello')
        self.assertEqual(state['outbox'][-1]['target'], 'comment:BV1xx411c7mD:123:456')

        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={'messageId': '778'}) as send:
            root_only = bili.execute(
                'send',
                {'target': 'comment:av123:42', 'text': 'hi'},
                copy.deepcopy(bili.SEED),
                self.ctx(),
            )
        self.assertTrue(root_only['sent'])
        self.assertEqual(send.call_args.args[2], {'type': 1, 'resource': 'av123', 'root': 42, 'parent': None})

    def test_non_video_comment_targets_map_to_type_and_numeric_oid(self):
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={'messageId': '779'}) as send:
            dynamic = bili.execute(
                'send',
                {'target': 'comment:dynamic:999:101:102', 'text': 'hello'},
                copy.deepcopy(bili.SEED),
                self.ctx(),
            )
        self.assertTrue(dynamic['sent'])
        self.assertEqual(send.call_args.args[2], {'type': 17, 'resource': '999', 'root': 101, 'parent': 102})
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={'messageId': '780'}) as send:
            article = bili.execute(
                'send',
                {'target': 'comment:article:555', 'text': 'hello'},
                copy.deepcopy(bili.SEED),
                self.ctx(),
            )
        self.assertTrue(article['sent'])
        self.assertEqual(send.call_args.args[2], {'type': 12, 'resource': '555', 'root': None, 'parent': None})
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={'messageId': '781'}) as send:
            fallback = bili.execute(
                'send',
                {'target': 'comment:type99:777:5', 'text': 'hello'},
                copy.deepcopy(bili.SEED),
                self.ctx(),
            )
        self.assertTrue(fallback['sent'])
        self.assertEqual(send.call_args.args[2], {'type': 99, 'resource': '777', 'root': 5, 'parent': None})

    def test_comment_send_rejects_bad_targets_and_images(self):
        ctx = self.ctx()
        with self.assertRaisesRegex(ValueError, 'supports text only'):
            bili.execute(
                'send',
                {'target': 'comment:BV1xx411c7mD', 'image': 'https://example.invalid/a.jpg'},
                copy.deepcopy(bili.SEED),
                ctx,
            )
        with self.assertRaisesRegex(ValueError, 'comment target video'):
            bili.execute(
                'send',
                {'target': 'comment:bad', 'text': 'hi'},
                copy.deepcopy(bili.SEED),
                ctx,
            )
        with self.assertRaisesRegex(ValueError, 'root must be a comment ID'):
            bili.execute(
                'send',
                {'target': 'comment:123:not-an-id', 'text': 'hi'},
                copy.deepcopy(bili.SEED),
                ctx,
            )
        with self.assertRaisesRegex(ValueError, 'comment target ID'):
            bili.execute(
                'send',
                {'target': 'comment:dynamic:not-an-id', 'text': 'hi'},
                copy.deepcopy(bili.SEED),
                ctx,
            )

    def test_message_peer_comment_target_works_through_send_job(self):
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={'messageId': '900'}) as send, \
             patch.object(bili, '_save_bili_state'):
            result = bili.send_job(
                'me',
                {'apiURL': 'https://api.invalid'},
                {'peer': 'comment:12345:50:101', 'message': {'text': 'reply'}},
            )
        self.assertTrue(result['sent'])
        self.assertEqual(send.call_args.args[2], {'type': 1, 'resource': '12345', 'root': 50, 'parent': 101})
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={'messageId': '901'}) as send, \
             patch.object(bili, '_save_bili_state'):
            dynamic = bili.send_job(
                'me',
                {'apiURL': 'https://api.invalid'},
                {'peer': 'comment:dynamic:12345:50:101', 'message': {'text': 'reply'}},
            )
        self.assertTrue(dynamic['sent'])
        self.assertEqual(send.call_args.args[2], {'type': 17, 'resource': '12345', 'root': 50, 'parent': 101})

    def test_rejection_maps_to_sent_false_and_unknown_to_unknown(self):
        state = copy.deepcopy(bili.SEED)
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', side_effect=bili.c.HttpError('rejected', rejected=True)):
            rejected = bili.execute(
                'send', {'target': 'comment:123', 'text': 'hello'}, state, self.ctx())
        self.assertFalse(rejected['sent'])
        self.assertEqual(rejected['error'], 'rejected')
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', side_effect=bili.c.HttpError('timeout', rejected=False)):
            unknown = bili.execute(
                'send', {'target': 'comment:123', 'text': 'hello'}, copy.deepcopy(bili.SEED), self.ctx())
        self.assertEqual(unknown['sent'], 'unknown')
        self.assertEqual(unknown['error'], 'timeout')


class BiliNativeCommentTests(unittest.TestCase):
    def fake_sdk(self, root: Path) -> None:
        package = root / 'bilibili_api'
        (package / 'exceptions').mkdir(parents=True)
        (package / 'utils').mkdir()
        (package / '__init__.py').write_text('from . import comment\n', encoding='utf-8')
        (package / 'exceptions' / '__init__.py').write_text(
            'class ResponseCodeException(Exception):\n    pass\n'
            'class ArgsException(Exception):\n    pass\n'
            'class StatementException(Exception):\n    pass\n',
            encoding='utf-8',
        )
        (package / 'utils' / '__init__.py').write_text('', encoding='utf-8')
        (package / 'utils' / 'network.py').write_text(
            'class Credential:\n'
            '    def __init__(self, **kwargs):\n'
            '        self.kwargs = kwargs\n',
            encoding='utf-8',
        )
        (package / 'utils' / 'aid_bvid_transformer.py').write_text(
            'def bvid2aid(bvid):\n'
            '    assert bvid == "BV1xx411c7mD"\n'
            '    return 111\n',
            encoding='utf-8',
        )
        (package / 'comment.py').write_text(
            'import json, os\n'
            'from enum import Enum\n'
            'from .exceptions import ResponseCodeException\n'
            'class CommentResourceType(Enum):\n'
            '    VIDEO = 1\n'
            '    ARTICLE = 12\n'
            '    DYNAMIC = 17\n'
            'async def send_comment(text, oid, type_, root=None, parent=None, credential=None, pic=None):\n'
            '    if os.environ.get("FAKE_COMMENT_FAIL"):\n'
            '        raise ResponseCodeException("blocked")\n'
            '    with open(os.environ["FAKE_COMMENT_LOG"], "w", encoding="utf-8") as handle:\n'
            '        handle.write(json.dumps({"text": text, "oid": oid, "type": type_.value,\n'
            '            "root": root, "parent": parent, "sessdata": credential.kwargs["sessdata"]}))\n'
            '    return {"rpid": 777, "rpid_str": "777"}\n',
            encoding='utf-8',
        )
        (package / 'user.py').write_text(
            'import os\n'
            'async def get_self_info(credential):\n'
            '    return {"level": int(os.environ.get("FAKE_LEVEL", "1"))}\n',
            encoding='utf-8',
        )

    def run_comment(self, payload, extra_env=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.fake_sdk(root)
        credential_file = root / 'credential.json'
        credential_file.write_text(json.dumps({'sessdata': 'sess', 'bili_jct': 'csrf'}), encoding='utf-8')
        log = root / 'comment.jsonl'
        env = dict(os.environ)
        env.update({
            'PYTHONPATH': str(root),
            'BILI_CREDENTIAL_FILE': str(credential_file),
            'FAKE_COMMENT_LOG': str(log),
            **(extra_env or {}),
        })
        proc = subprocess.run(
            [sys.executable, str(REPO / 'plugins/channel/bili/native.py'), 'comment'],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        return proc, log

    def test_comment_helper_converts_bvid_and_returns_message_id(self):
        proc, log = self.run_comment({'resource': 'BV1xx411c7mD', 'text': 'hello', 'root': 123, 'parent': 456})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertEqual(output['messageId'], '777')
        recorded = json.loads(log.read_text(encoding='utf-8'))
        self.assertEqual(recorded, {
            'text': 'hello', 'oid': 111, 'type': 1, 'root': 123, 'parent': 456, 'sessdata': 'sess'})

    def test_comment_helper_reports_api_rejection(self):
        proc, _ = self.run_comment({'resource': '123', 'text': 'hello'}, {'FAKE_COMMENT_FAIL': '1'})
        self.assertEqual(proc.returncode, 3)
        self.assertIn('blocked', proc.stderr)
        self.assertEqual(proc.stdout, '')

    def test_comment_helper_supports_non_video_resource_type(self):
        proc, log = self.run_comment({'type': 17, 'resource': '999', 'text': 'hello', 'root': 50, 'parent': 101})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertEqual(output['messageId'], '777')
        self.assertEqual(output['oid'], 999)
        self.assertEqual(output['type'], 17)
        recorded = json.loads(log.read_text(encoding='utf-8'))
        self.assertEqual(recorded, {
            'text': 'hello', 'oid': 999, 'type': 17, 'root': 50, 'parent': 101, 'sessdata': 'sess'})

    def test_comment_helper_normalizes_mention_spacing(self):
        proc, log = self.run_comment({'resource': '123', 'text': '@ 小明 hello'})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recorded = json.loads(log.read_text(encoding='utf-8'))
        self.assertEqual(recorded['text'], '@小明 hello')

    def test_comment_helper_rejects_level_zero_account(self):
        proc, _ = self.run_comment({'resource': '123', 'text': 'hello'}, {'FAKE_LEVEL': '0'})
        self.assertEqual(proc.returncode, 3)
        self.assertIn('level is 0', proc.stderr)
        self.assertEqual(proc.stdout, '')

    def test_comment_helper_rejects_non_numeric_resource_for_non_video(self):
        proc, _ = self.run_comment({'type': 17, 'resource': 'BV1xx411c7mD', 'text': 'hello'})
        self.assertEqual(proc.returncode, 2)
        self.assertIn('positive numeric ID', proc.stderr)


class BiliDeviceTests(unittest.TestCase):
    def test_device_ensure_persists_and_reuses_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'me.device.json'
            calls = []
            now_ms = 1_700_000_000_000
            now_s = now_ms // 1000

            def fake_request(url, *, method='GET', headers=None, form=None, timeout=8.0):
                calls.append((url, method))
                if 'finger/spi' in url:
                    return {'code': 0, 'data': {'b_3': 'bv3', 'b_4': 'bv4'}}
                if 'GenWebTicket' in url:
                    return {'code': 0, 'data': {'ticket': 'ticket-1', 'created_at': now_s, 'ttl': 259200}}
                raise AssertionError(url)

            with patch.object(bili.device_mod, '_request_json', side_effect=fake_request):
                device = bili.device_mod.ensure(path, {'bili_jct': 'csrf'}, now_ms=now_ms)
                self.assertEqual(device['buvid3'], 'bv3')
                self.assertEqual(device['buvid4'], 'bv4')
                self.assertEqual(device['b_nut'], str(now_s))
                self.assertTrue(device['_uuid'].endswith('infoc'))
                self.assertEqual(device['bili_ticket'], 'ticket-1')
                self.assertEqual(len(calls), 2)
                calls.clear()
                again = bili.device_mod.ensure(path, {'bili_jct': 'csrf'}, now_ms=now_ms + 1000)
                self.assertEqual(again['bili_ticket'], 'ticket-1')
                self.assertEqual(calls, [])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_credential_loads_persisted_device_cookies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            utils = root / 'bilibili_api' / 'utils'
            utils.mkdir(parents=True)
            (root / 'bilibili_api' / '__init__.py').write_text('', encoding='utf-8')
            (utils / '__init__.py').write_text('', encoding='utf-8')
            (utils / 'network.py').write_text(
                'class Credential:\n'
                '    def __init__(self, **kwargs):\n'
                '        self.kwargs = kwargs\n',
                encoding='utf-8',
            )
            credential_file = root / 'me.json'
            credential_file.write_text(json.dumps({'sessdata': 'sess', 'bili_jct': 'csrf'}), encoding='utf-8')
            device_file = root / 'me.device.json'
            device_file.write_text(json.dumps({
                'buvid3': 'bv3', 'buvid4': 'bv4', 'b_nut': '123', '_uuid': 'uuid', 'bili_ticket': 'ticket',
            }), encoding='utf-8')
            script = (
                'import json, sys\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'from bili_auth import credential\n'
                'print(json.dumps(credential().kwargs))\n'
            )
            env = {
                **os.environ,
                'PYTHONPATH': str(root),
                'BILI_CREDENTIAL_FILE': str(credential_file),
                'BILI_DEVICE_FILE': str(device_file),
            }
            output = subprocess.check_output(
                [sys.executable, '-c', script, str(REPO / 'plugins/channel/bili')],
                env=env,
                text=True,
            )
            values = json.loads(output)
            self.assertEqual(values['buvid3'], 'bv3')
            self.assertEqual(values['buvid4'], 'bv4')
            self.assertEqual(values['b_nut'], '123')
            self.assertEqual(values['_uuid'], 'uuid')
            self.assertEqual(values['bili_ticket'], 'ticket')


class BiliCommentSafetyTests(unittest.TestCase):
    def ctx(self):
        return SimpleNamespace(
            config={'accounts': {'me': {'apiURL': 'https://api.invalid'}}},
            agent={'channel': 'bili', 'account': 'me'},
            turn=None,
        )

    def credential(self):
        return {'sessdata': 'mock-session', 'bili_jct': 'mock-csrf', 'dedeuserid': '999'}

    def test_verify_visibility_reads_root_and_reply_state(self):
        config = {'apiURL': 'https://api.invalid'}
        credential = self.credential()
        with patch.dict(os.environ, {'BILI_VERIFY_DELAY_S': '0'}):
            with patch.object(bili.c, 'http_json', return_value={'data': {'root': {'state': 0}}}) as http:
                self.assertEqual(
                    bili._verify_comment_visibility(config, credential, 111, 1, '777', None), 0)
                self.assertIn('/x/v2/reply/detail?', http.call_args.args[0])
                self.assertIn('root=777', http.call_args.args[0])
            with patch.object(bili.c, 'http_json', return_value={'data': {'root': {'state': 17}}}):
                self.assertEqual(
                    bili._verify_comment_visibility(config, credential, 111, 1, '777', None), 17)
            with patch.object(bili.c, 'http_json', side_effect=bili.c.HttpError('down')):
                self.assertIsNone(
                    bili._verify_comment_visibility(config, credential, 111, 1, '777', None))
            reply_payload = {'data': {'root': {'replies': [{'rpid': 777, 'state': 17}]}, 'replies': []}}
            with patch.object(bili.c, 'http_json', return_value=reply_payload) as http:
                self.assertEqual(
                    bili._verify_comment_visibility(config, credential, 111, 1, '777', 50), 17)
                self.assertIn('root=50', http.call_args.args[0])

    def test_send_comment_rejects_level_zero_before_running_sender(self):
        target = {'type': 1, 'resource': '123', 'root': None, 'parent': None}
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_comment_level', return_value=0), \
             patch.object(bili.subprocess, 'run') as run:
            with self.assertRaises(bili.BiliSendError) as raised:
                bili._send_comment('me', {'apiURL': 'https://api.invalid'}, target, 'hi')
        self.assertTrue(raised.exception.rejected)
        self.assertIn('level is 0', str(raised.exception))
        run.assert_not_called()

    def test_send_comment_verifies_visibility_and_maps_native_error(self):
        target = {'type': 1, 'resource': 'BV1xx411c7mD', 'root': None, 'parent': None}
        config = {'apiURL': 'https://api.invalid'}
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({'messageId': '777', 'oid': 111, 'type': 1}),
            stderr='',
        )
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_comment_level', return_value=1), \
             patch.object(bili.subprocess, 'run', return_value=completed) as run, \
             patch.object(bili, '_verify_comment_visibility', return_value=17) as verify:
            result = bili._send_comment('me', config, target, 'hi')
        self.assertEqual(result['visibility'], 'hidden')
        self.assertEqual(result['state'], 17)
        verify.assert_called_once()
        self.assertTrue(run.call_args.kwargs['env']['BILI_DEVICE_FILE'].endswith('me.device.json'))
        rejected = SimpleNamespace(
            returncode=3,
            stdout='',
            stderr=json.dumps({'error': 'Bilibili API error 12015: captcha', 'code': 12015}),
        )
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_comment_level', return_value=1), \
             patch.object(bili.subprocess, 'run', return_value=rejected):
            with self.assertRaises(bili.BiliSendError) as raised:
                bili._send_comment('me', config, target, 'hi')
        self.assertEqual(raised.exception.code, 12015)
        self.assertTrue(raised.exception.rejected)
        self.assertIn('captcha', str(raised.exception))

    def test_comment_risk_and_hidden_pause_writes(self):
        state = copy.deepcopy(bili.SEED)
        ctx = self.ctx()
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', side_effect=bili.BiliSendError(
                 'Bilibili API error 12015: captcha', rejected=True, code=12015)):
            receipt = bili.execute('send', {'target': 'comment:123', 'text': 'hi'}, state, ctx)
        self.assertFalse(receipt['sent'])
        self.assertEqual(receipt['code'], 12015)
        self.assertIn('paused', receipt['error'])
        guard = state['writeGuards']['me']
        self.assertGreater(guard['pauseUntil'], guard['lastCommentAt'])
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment') as second:
            blocked = bili.execute('send', {'target': 'comment:123', 'text': 'again'}, state, ctx)
        self.assertFalse(blocked['sent'])
        self.assertIn('paused', blocked['error'])
        second.assert_not_called()

        state2 = copy.deepcopy(bili.SEED)
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili, '_send_comment', return_value={
                 'messageId': '777', 'visibility': 'hidden', 'state': 17}):
            hidden = bili.execute('send', {'target': 'comment:123', 'text': 'hi'}, state2, ctx)
        self.assertEqual(hidden['sent'], 'unknown')
        self.assertEqual(hidden['visibility'], 'hidden')
        self.assertIn('self-only', hidden['error'])
        self.assertEqual(state2['outbox'][-1]['sent'], 'unknown')
        self.assertGreater(state2['writeGuards']['me']['pauseUntil'], 0)

    def test_comment_spacing_limits_rapid_second_send(self):
        state = copy.deepcopy(bili.SEED)
        ctx = self.ctx()
        now = 1_700_000_000_000
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili.c, 'now_ms', return_value=now), \
             patch.object(bili, '_send_comment', return_value={
                 'messageId': '1', 'visibility': 'public', 'state': 0}) as send:
            first = bili.execute('send', {'target': 'comment:123', 'text': 'one'}, state, ctx)
            second = bili.execute('send', {'target': 'comment:123', 'text': 'two'}, state, ctx)
        self.assertTrue(first['sent'])
        self.assertFalse(second['sent'])
        self.assertIn('wait', second['error'])
        self.assertEqual(send.call_count, 1)
        with patch.object(bili, 'credentials', return_value=self.credential()), \
             patch.object(bili.c, 'now_ms', return_value=now + bili.COMMENT_MIN_GAP_MS), \
             patch.object(bili, '_send_comment', return_value={
                 'messageId': '2', 'visibility': 'public', 'state': 0}):
            third = bili.execute('send', {'target': 'comment:123', 'text': 'three'}, state, ctx)
        self.assertTrue(third['sent'])


class BiliMessageReplyRoutingTests(unittest.TestCase):
    def test_agent_reply_target_keeps_peer_suffix_and_reaches_send_job(self):
        from multi_freehand.runtime import messages

        credential = {'sessdata': 'mock-session', 'bili_jct': 'mock-csrf', 'dedeuserid': '999'}
        for peer in ('431369758', 'comment:123:50:101', 'comment:dynamic:999:50:101'):
            source = messages.channel_address('bili', 'me', peer)
            parsed = messages.parse_address(source)
            self.assertEqual(parsed['channel'], 'bili')
            self.assertEqual(parsed['account'], 'me')
            self.assertEqual(parsed['peer'], peer)
            self.assertEqual(bili.c.channel_target({'target': source}), peer)
            rendered = messages.render_message_text({'source': source, 'target': 'agent:chat-me', 'message': {}})
            self.assertIn(f'source: {source}', rendered)
            job = {'peer': parsed['peer'], 'message': {'text': 'reply'}}
            with patch.object(bili, 'credentials', return_value=credential), \
                 patch.object(bili.c, 'load_state', return_value=copy.deepcopy(bili.SEED)), \
                 patch.object(bili, '_save_bili_state'):
                if peer == '431369758':
                    with patch.object(bili, 'api', return_value={'msg_key': '9001'}) as api:
                        result = bili.send_job('me', {'apiURL': 'https://api.invalid'}, job)
                    self.assertTrue(result['sent'])
                    self.assertEqual(result['messageId'], '9001')
                    self.assertEqual(api.call_args.args[2], '/web_im/v1/web_im/send_msg')
                    self.assertEqual(api.call_args.args[3]['msg[receiver_id]'], peer)
                else:
                    with patch.object(bili, '_send_comment', return_value={'messageId': '9002'}) as send:
                        result = bili.send_job('me', {'apiURL': 'https://api.invalid'}, job)
                    self.assertTrue(result['sent'])
                    self.assertEqual(result['messageId'], '9002')
                    self.assertEqual(send.call_args.args[2], bili._parse_comment_target(peer))


class BiliStateLockTests(IsolatedPollHome):
    def test_main_persists_with_locked_save_under_run_domain(self):
        def fake_run_domain(*args, **kwargs):
            kwargs["persist"]({"outbox": [{"messageId": "1"}]})
            return 0

        with patch.object(bili.c, "run_domain", side_effect=fake_run_domain), \
             patch.object(bili, "_save_bili_state_locked") as locked, \
             patch.object(bili, "_save_bili_state") as unlocked, \
             patch.object(sys, "argv", ["bili"]):
            self.assertEqual(bili.main(), 0)
        locked.assert_called_once_with({"outbox": [{"messageId": "1"}]}, owner="domain")
        unlocked.assert_not_called()

    def test_save_bili_state_uses_shared_lock(self):
        with patch.object(bili.c, "state_lock", wraps=bili.c.state_lock) as lock, \
             patch.object(bili, "_save_bili_state_locked") as locked:
            bili._save_bili_state({"outbox": []}, owner="domain")
        lock.assert_called_once_with(bili.PDIR)
        locked.assert_called_once_with({"outbox": []}, owner="domain", account=None)


    def test_poll_save_locked_path_does_not_reenter_state_lock(self):
        state = copy.deepcopy(bili.SEED)
        with patch.object(bili, "_save_bili_state_locked") as locked, \
             patch.object(bili, "_save_bili_state") as public:
            bili._save_poll_state(state, "default", locked=True)
        locked.assert_called_once_with(state, owner="poll", account="default")
        public.assert_not_called()

    def test_poll_account_propagates_locked_save_mode(self):
        state = copy.deepcopy(bili.SEED)
        state["pollProgress"] = {
            "default": {
                "pending": [],
                "replies": {"fresh": True, "baseline": True, "rows": [], "ready": True, "next": None},
                "at": {"fresh": True, "baseline": True, "rows": [], "ready": True, "next": None},
            }
        }
        with patch.object(bili, "credentials", return_value={"dedeuserid": "0"}), \
             patch.object(bili, "_followings_ids", return_value=set()), \
             patch.object(bili, "_save_poll_state") as save:
            self.assertTrue(bili._poll_account("default", {"poll": {}}, state, 1, locked=True))
        self.assertTrue(save.call_args_list)
        self.assertTrue(all(call.kwargs.get("locked") is True for call in save.call_args_list))


class BiliPollSafetyTests(unittest.TestCase):
    def test_total_timeout_is_finite_configurable_and_bounded(self):
        self.assertEqual(bili._poll_total_timeout({}), bili.POLL_DEFAULT_TOTAL_TIMEOUT_S)
        self.assertEqual(bili._poll_total_timeout({"poll": {"totalTimeoutS": 3}}), 3.0)
        self.assertEqual(
            bili._poll_total_timeout({"poll": {"totalTimeoutS": 999999}}),
            bili.POLL_MAX_TOTAL_TIMEOUT_S,
        )
        self.assertEqual(
            bili._poll_total_timeout({"poll": {"totalTimeoutS": "invalid"}}),
            bili.POLL_DEFAULT_TOTAL_TIMEOUT_S,
        )
        self.assertEqual(
            bili._poll_total_timeout({"poll": {"totalTimeoutS": 0}}),
            bili.POLL_DEFAULT_TOTAL_TIMEOUT_S,
        )

    def test_inbound_delivery_obeys_remaining_poll_budget(self):
        def slow_receive(*_args, **_kwargs):
            time.sleep(0.2)
            return {"accepted": True}

        started = time.monotonic()
        with patch.object(bili.c, "receive_raw_event", side_effect=slow_receive):
            with self.assertRaises(bili.PollRequestTimeout):
                bili._receive_poll_event(
                    "default", "event-1", "123", {}, {},
                    sender="456", scope="user", delivery_mode="queue",
                    deadline=time.monotonic() + 0.01,
                )
        self.assertLess(time.monotonic() - started, 0.15)

    def test_poll_does_not_mark_complete_if_followings_refresh_exhausts_budget(self):
        state = copy.deepcopy(bili.SEED)
        state["pollProgress"] = {
            "default": {
                "pending": [],
                "replies": {"fresh": True, "baseline": True, "rows": [], "ready": True, "next": None},
                "at": {"fresh": True, "baseline": True, "rows": [], "ready": True, "next": None},
            }
        }

        def slow_followings(*_args, **_kwargs):
            time.sleep(0.03)
            return set()

        with patch.object(bili, "credentials", return_value={"dedeuserid": "0"}), \
             patch.object(bili, "_followings_ids", side_effect=slow_followings), \
             patch.object(bili, "_save_poll_state"):
            complete = bili._poll_account(
                "default", {"poll": {}}, state, 1,
                deadline=time.monotonic() + 0.005,
            )
        self.assertFalse(complete)
        self.assertEqual(state["pollHealth"]["default"]["phase"], "followings")
        self.assertTrue(state["pollHealth"]["default"]["incomplete"])

    def test_poll_returns_incomplete_before_starting_next_request(self):
        state = copy.deepcopy(bili.SEED)
        state["pollProgress"] = {
            "default": {
                "pending": [{"peer": "123", "before": 1, "rows": [], "ready": False}],
                "replies": {"fresh": True, "baseline": True, "rows": [], "ready": True, "next": None},
                "at": {"fresh": True, "baseline": True, "rows": [], "ready": True, "next": None},
            }
        }
        with patch.object(bili, "credentials", return_value={"dedeuserid": "0"}), \
             patch.object(bili, "_followings_ids", return_value=set()), \
             patch.object(bili, "_save_poll_state"), \
             patch.object(bili, "_messages", side_effect=AssertionError("budget must stop before GET")):
            complete = bili._poll_account(
                "default", {"poll": {"requestTimeoutS": 20}}, state, 1,
                deadline=time.monotonic() + 0.01,
            )
        self.assertFalse(complete)
        self.assertEqual(state["pollHealth"]["default"]["phase"], "messages")
        self.assertTrue(state["pollHealth"]["default"]["incomplete"])

    def test_poll_health_progress_count_is_bounded(self):
        state = copy.deepcopy(bili.SEED)
        with patch.object(bili, "POLL_HEALTH_MAX_PROGRESS", 2):
            for _ in range(4):
                bili._mark_poll_health(state, "me", "messages", "page", save=False)
        health = state["pollHealth"]["me"]
        self.assertEqual(health["phase"], "messages")
        self.assertEqual(health["reason"], "page")
        self.assertEqual(health["progressCount"], 2)
        self.assertFalse(health["incomplete"])


class BiliAuthEnvironmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        spec = importlib.util.spec_from_file_location(
            "bili_auth_env", REPO / "plugins/channel/bili/auth.py"
        )
        self.auth = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.auth)
        self.bin_dir = self.root / "venv" / "bin"
        self.bin_dir.mkdir(parents=True)
        self.python = self.bin_dir / "python"
        self.python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.python.chmod(0o755)
        self.bili = self.bin_dir / "bili"
        self.bili.write_text(f"#!{self.python}\n", encoding="utf-8")
        self.bili.chmod(0o755)

    def _dependency_environments(self, accounts):
        auth_path = REPO / "plugins/channel/bili/auth.py"
        env = {
            "PATH": str(self.root / "empty-path"),
            "MULTI_FREEHAND_HOME": str(self.root / "home"),
        }
        proc = subprocess.run(
            [sys.executable, str(auth_path), "--dependency-environments"],
            input=json.dumps({"accounts": accounts}),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_real_command_uses_bili_next_to_account_python(self):
        env = {
            "PATH": str(self.root / "empty-path"),
            "MULTI_FREEHAND_HOME": str(self.root / "home"),
        }
        settings = {"python": str(self.python)}
        self.assertEqual(self.auth._real_command(env, settings), [str(self.bili.resolve())])
        self.assertEqual(
            self.auth.python_command({"cli": [str(self.bili)]}, env),
            str(self.python),
        )

    def test_dependency_environments_use_existing_bili_and_its_python(self):
        targets = self._dependency_environments({"me": {"python": str(self.python)}})
        self.assertEqual(
            targets["bili_cli"],
            [{"command": str(self.bili.resolve()), "python": str(self.python)}],
        )
        self.assertEqual(targets["qrcode"], [{"python": str(self.python)}])
        self.assertEqual(targets["bilibili_api"], [{"python": str(self.python)}])

    def test_dependency_environments_install_bili_into_account_python_when_missing(self):
        self.bili.unlink()
        targets = self._dependency_environments({"me": {"python": str(self.python)}})
        self.assertEqual(
            targets["bili_cli"],
            [{"command": str(self.bili), "python": str(self.python)}],
        )
        self.assertEqual(targets["qrcode"], [{"python": str(self.python)}])
        self.assertEqual(targets["bilibili_api"], [{"python": str(self.python)}])


class BiliNativeQrTests(unittest.TestCase):
    def test_native_qr_script_outputs_data_uri(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath('qrcode.py').write_text(
                'class _Image:\n'
                '    def save(self, buffer, format=None):\n'
                '        buffer.write(b"PNG")\n'
                'def make(text):\n'
                '    assert text == "https://example.invalid/qr"\n'
                '    return _Image()\n',
                encoding='utf-8',
            )
            env = dict(os.environ)
            env['PYTHONPATH'] = tmp + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
            script = str(REPO / 'plugins/channel/bili/native.py')
            proc = subprocess.run(
                [sys.executable, script, 'qr', 'https://example.invalid/qr'],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, 'data:image/png;base64,UE5H')


if __name__ == '__main__':
    unittest.main()
