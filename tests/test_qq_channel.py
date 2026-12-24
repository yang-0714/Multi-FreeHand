"""QQ raw routing, listener and bot identity tests; never send platform messages."""
from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
PLUGINS = Path(os.environ.get('MULTI_FREEHAND_TEST_PLUGINS', REPO / 'plugins'))
spec = importlib.util.spec_from_file_location('qq_channel_tested', PLUGINS / 'channel/qq/runtime.py')
assert spec and spec.loader
qq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qq)


def event(kind='C2C_MESSAGE_CREATE'):
    data = {'id': 'msg_test', 'content': 'test inbound',
            'author': {'user_openid': 'user_test'}}
    if kind != 'C2C_MESSAGE_CREATE':
        data['author'] = {'member_openid': 'member_test'}
        data['group_openid'] = 'group_test'
    return {'op': 0, 's': 5, 't': kind, 'd': data}


class QQChannelTests(unittest.TestCase):
    def test_native_c2c_routing(self):
        raw = event()
        before = copy.deepcopy(raw)
        self.assertEqual(qq.event_meta(raw), {'id': 'msg_test', 'target': 'user_test',
                                             'sender': 'user_test', 'scope': 'user',
                                             'delivery': 'queue'})
        self.assertEqual(raw, before)

    def test_native_group_routing(self):
        for kind, delivery in (
            ('GROUP_AT_MESSAGE_CREATE', 'steer'),
            ('GROUP_MESSAGE_CREATE', 'none'),
        ):
            raw = event(kind)
            before = copy.deepcopy(raw)
            self.assertEqual(qq.event_meta(raw), {'id': 'msg_test', 'target': 'group_test',
                                                 'sender': 'member_test', 'scope': 'group',
                                                 'delivery': delivery})
            self.assertEqual(raw, before)

    def test_non_message_and_incomplete_frames_are_not_delivered(self):
        for raw in (None, [], {}, {'op': 0, 't': 'READY', 'd': {'id': 'x', 'target': 'y'}},
                    {'t': 'C2C_MESSAGE_CREATE', 'd': {'id': 'x'}}):
            self.assertIsNone(qq.event_meta(raw))

    def test_raw_receive_routes_without_rewriting_and_dedupes_by_account(self):
        raw = event('GROUP_AT_MESSAGE_CREATE')
        state = qq.c.channel_seed()
        ctx = SimpleNamespace(agent={'channel': 'qq', 'account': 'bound'}, config={})
        with patch.object(qq.c, 'ensure_chat_receive', return_value={'id': 'turn_test'}) as route:
            result = qq.execute('receive', {'event': raw}, state, ctx)
            self.assertEqual(result, {'id': 'turn_test'})
            route.assert_called_once_with(
                'qq', 'bound', 'group_test', raw, delivery='steer', description='test inbound'
            )
            self.assertIs(route.call_args.args[3], raw)
            duplicate = qq.execute('receive', {'event': raw}, state, ctx)
            self.assertEqual(duplicate, {'duplicate': True, 'id': 'msg_test'})
            self.assertEqual(route.call_count, 1)
            qq.execute('receive', {'account': 'other', 'event': raw}, state, ctx)
            self.assertEqual(route.call_count, 2)
        self.assertEqual(state['conversations']['bound:group_test']['scope'], 'group')
        self.assertEqual(state['inbox'][0]['turn'], 'turn_test')

    def test_listener_hello_heartbeat_sequence_and_raw_delivery(self):
        raw = event('GROUP_AT_MESSAGE_CREATE')
        state = qq.c.channel_seed()
        ws = Mock()
        timers = []

        def make_timer(interval, callback, args=()):
            timer = Mock()
            timer.callback, timer.args, timer.interval = callback, args, interval
            timers.append(timer)
            return timer

        frames = iter([{'op': 10, 'd': {'heartbeat_interval': 45000}},
                       {'op': 0, 's': 4, 't': 'READY'}, raw,
                       {'op': 7}])

        def recv():
            frame = next(frames)
            if frame['op'] == 7:
                timers[0].callback(*timers[0].args)
            return json.dumps(frame)

        ws.recv_text.side_effect = recv
        output = io.StringIO()
        with patch.object(qq.signal, 'signal'), \
             patch.object(qq, 'token', return_value='fake_access_token'), \
             patch.object(qq.c, 'http_json', return_value={'url': 'wss://example.invalid'}), \
             patch.object(qq, 'WebSocket', return_value=ws), \
             patch.object(qq.threading, 'Timer', side_effect=make_timer), \
             patch.object(qq.c, 'load_state', return_value=state), \
             patch.object(qq.c, 'receive_raw_event', return_value={'id': 'turn_test'}) as receive, \
             patch.object(qq.c, 'save_state') as save, patch('sys.stdout', output):
            with self.assertRaisesRegex(RuntimeError, 'new connection'):
                qq.listen('bound', {})
        sent = [json.loads(call.args[0]) for call in ws.send_text.call_args_list]
        self.assertEqual(sent[0], {'op': 1, 'd': None})
        self.assertEqual(sent[1]['d']['token'], 'QQBot fake_access_token')
        self.assertEqual(sent[1]['d']['intents'], 1 << 25)
        self.assertEqual(sent[2], {'op': 1, 'd': 5})
        self.assertEqual([timer.interval for timer in timers], [45, 45])
        timers[-1].cancel.assert_called_once()
        ws.close.assert_called_once()
        receive.assert_called_once_with('qq', 'bound', 'msg_test', 'group_test', raw, state,
                                        sender='member_test', scope='group', delivery='steer',
                                        description='test inbound')
        save.assert_called_once_with(qq.PDIR, state)
        self.assertIn({'connected': True, 'account': 'bound'},
                      [json.loads(line) for line in output.getvalue().splitlines()])

    def test_send_uses_bound_account_group_memory_and_passive_reply_sequence(self):
        bound = {'baseURL': 'https://bound.invalid'}
        ctx = SimpleNamespace(agent={'channel': 'qq', 'account': 'bound'},
                              config={'accounts': {'bound': bound, 'default': {}}}, turn='turn_test')
        state = qq.c.channel_seed()
        state['conversations']['bound:group_test'] = {'scope': 'group'}
        state['outbox'] = [{'account': 'bound', 'replyTo': 'incoming'},
                           {'account': 'other', 'replyTo': 'incoming'}]
        with patch.object(qq, 'api', return_value={'id': 'sent_test'}) as api:
            result = qq.execute('send', {'target': 'channel:qq:bound:group_test', 'text': 'reply',
                                         'replyTo': 'incoming'}, state, ctx)
        api.assert_called_once_with('bound', bound, '/v2/groups/group_test/messages', 'POST',
                                    {'content': 'reply', 'msg_type': 0, 'msg_id': 'incoming', 'msg_seq': 2})
        self.assertTrue(result['sent'])
        self.assertEqual(result['account'], 'bound')
        self.assertEqual(result['target'], 'group_test')
        self.assertEqual(result['replyTo'], 'incoming')
        self.assertEqual(result['scope'], 'group')
        self.assertNotIn('scope', state['outbox'][-1])

    def test_send_rich_media_uploads_then_sends_with_type_mapping(self):
        bound = {'baseURL': 'https://bound.invalid'}
        ctx = SimpleNamespace(agent={'channel': 'qq', 'account': 'bound'},
                              config={'accounts': {'bound': bound, 'default': {}}}, turn='turn_test')
        for field, file_type in (('image', 1), ('video', 2), ('audio', 3), ('file', 4)):
            state = qq.c.channel_seed()
            state['conversations']['bound:group_test'] = {'scope': 'group'}
            url = f'https://media.invalid/{field}'
            with patch.object(qq, 'api',
                              side_effect=[{'file_info': f'fi-{field}'}, {'id': f'sent-{field}'}]) as api:
                result = qq.execute('send', {'target': 'channel:qq:bound:group_test', field: url,
                                             'replyTo': 'incoming', 'fileName': 'demo.bin'}, state, ctx)
            self.assertTrue(result['sent'])
            self.assertEqual(result['replyTo'], 'incoming')
            self.assertEqual(
                api.call_args_list[0].args,
                ('bound', bound, '/v2/groups/group_test/files', 'POST',
                 {'file_type': file_type, 'srv_send_msg': False, 'url': url, 'file_name': 'demo.bin'}),
            )
            self.assertEqual(
                api.call_args_list[1].args,
                ('bound', bound, '/v2/groups/group_test/messages', 'POST',
                 {'msg_type': 7, 'media': {'file_info': f'fi-{field}'},
                  'msg_id': 'incoming', 'msg_seq': 1}),
            )

    def test_send_file_info_and_invalid_payload(self):
        bound = {'baseURL': 'https://bound.invalid'}
        ctx = SimpleNamespace(agent={'channel': 'qq', 'account': 'bound'},
                              config={'accounts': {'bound': bound, 'default': {}}}, turn='turn_test')
        state = qq.c.channel_seed()
        with patch.object(qq, 'api', return_value={'id': 'sent_media'}) as api:
            result = qq.execute('send', {'target': 'channel:qq:bound:user_test',
                                         'fileInfo': 'existing_file_info'}, state, ctx)
        self.assertTrue(result['sent'])
        api.assert_called_once_with('bound', bound, '/v2/users/user_test/messages', 'POST',
                                    {'msg_type': 7, 'media': {'file_info': 'existing_file_info'}})
        with patch.object(qq, 'api',
                          side_effect=[{'id': 'sent_text'}, {'file_info': 'fi-img'},
                                       {'id': 'sent_img'}]) as api:
            result = qq.execute('send', {'target': 'channel:qq:bound:user_test', 'text': 'hi',
                                         'image': 'https://media.invalid/x.png'}, state, ctx)
        self.assertTrue(result['sent'])
        self.assertEqual(result['messageIds'], ['sent_text', 'sent_img'])
        self.assertEqual(len(result['parts']), 2)
        self.assertEqual(api.call_count, 3)
        self.assertEqual(api.call_args_list[0].args[4]['msg_type'], 0)
        self.assertEqual(api.call_args_list[2].args[4]['msg_type'], 7)
        with self.assertRaisesRegex(ValueError, 'at least one content field'):
            qq.execute('send', {'target': 'channel:qq:bound:user_test'}, state, ctx)

    def test_api_uses_qq_bot_authorization(self):
        config = {'baseURL': 'https://api.invalid', 'tokenURL': 'https://token.invalid'}
        credential = {'appId': 'test_app', 'appSecret': 'test_secret'}
        with patch.object(qq, 'credentials', return_value=credential), \
             patch.object(qq.c, 'http_json', side_effect=[{'access_token': 'test_token'}, {'id': 'sent'}]) as http:
            self.assertEqual(
                qq.api('default', config, '/v2/users/user/messages', 'POST', {'content': 'reply'}),
                {'id': 'sent'},
            )
        self.assertEqual(http.call_args_list[0].kwargs['body'],
                         {'appId': 'test_app', 'clientSecret': 'test_secret'})
        self.assertEqual(http.call_args_list[1].kwargs['headers']['authorization'], 'QQBot test_token')

    def test_verify_checks_token_and_gateway(self):
        config = {'baseURL': 'https://api.invalid', 'tokenURL': 'https://token.invalid'}
        credential = {'appId': 'test_app', 'appSecret': 'test_secret'}
        with patch.object(qq, 'credentials', return_value=credential), \
             patch.object(qq.c, 'http_json', side_effect=[
                 {'access_token': 'test_token'}, {'url': 'wss://gateway.invalid'},
             ]) as http:
            self.assertEqual(
                qq.verify('default', config),
                {'ok': True, 'account': 'default', 'appId': 'test_app', 'gateway': True},
            )
        self.assertEqual(http.call_args_list[1].kwargs['headers']['authorization'], 'QQBot test_token')
        with patch.object(qq, 'credentials', return_value=credential), \
             patch.object(qq.c, 'http_json', side_effect=[{'access_token': 'test_token'}, {}]):
            with self.assertRaisesRegex(ValueError, 'gateway URL'):
                qq.verify('default', config)

    def test_account_profile_uses_bot_profile(self):
        config = {'baseURL': 'https://api.invalid'}
        with patch.object(qq, 'api', return_value={'id': 'bot-1', 'username': '小鱼'}) as api:
            self.assertEqual(
                qq.account_profile('default', config),
                {'name': '小鱼', 'title': 'QQ:小鱼'},
            )
        api.assert_called_once_with('default', config, '/users/@me')
        with self.assertRaisesRegex(ValueError, 'not configured'):
            qq.account_profile('default', {})


if __name__ == '__main__':
    unittest.main()
