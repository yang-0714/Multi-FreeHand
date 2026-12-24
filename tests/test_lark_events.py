"""Keep CLI consume strict while native receive/webhook retain their own protocol."""
from __future__ import annotations
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('lark_event_plugin', REPO / 'plugins/channel/lark/runtime.py')
lark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lark)

class LarkEventTests(unittest.TestCase):
    def flat(self):
        return {'type': 'im.message.receive_v1', 'message_id': 'om_test',
                'chat_id': 'oc_test', 'chat_type': 'p2p', 'sender_id': 'ou_test', 'content': 'test inbound'}

    def native(self):
        return {'header': {'event_type': 'im.message.receive_v1'}, 'event': {
            'message': {'message_id': 'om_native', 'chat_id': 'oc_native', 'chat_type': 'group'},
            'sender': {'sender_type': 'user', 'sender_id': {'open_id': 'ou_native'}}}}

    def reaction(self):
        return {
            'schema': '2.0',
            'header': {'event_id': 'ev_reaction', 'event_type': 'im.message.reaction.created_v1'},
            'event': {
                'message_id': 'om_target',
                'operator_type': 'user',
                'reaction_type': {'emoji_type': 'DONE'},
                'user_id': {'open_id': 'ou_reactor'},
                'action_time': '1797412348009',
            },
        }

    def test_cli_standard_payload_unchanged(self):
        raw = self.flat(); before = json.dumps(raw, sort_keys=True)
        self.assertEqual(
            lark.event_meta(raw),
            {'id': 'om_test', 'target': 'oc_test', 'sender': 'ou_test', 'scope': 'p2p', 'mentions': None},
        )
        self.assertEqual(json.dumps(raw, sort_keys=True), before)

    def test_cli_rejects_id_alias(self):
        raw = self.flat(); raw['id'] = raw.pop('message_id')
        self.assertIsNone(lark.event_meta(raw))

    def test_cli_rejects_target_alias(self):
        raw = self.flat(); raw['target'] = raw.pop('chat_id')
        self.assertIsNone(lark.event_meta(raw))

    def test_cli_rejects_native_webhook_envelope(self):
        self.assertIsNone(lark.event_meta(self.native()))

    def test_cli_rejects_unwrapped_native_event(self):
        self.assertIsNone(lark.event_meta(self.native()['event']))

    def test_cli_rejects_legacy_id_target(self):
        self.assertIsNone(lark.event_meta({'id': 'om_test', 'target': 'oc_test', 'sender': 'ou_test', 'scope': 'group'}))

    def test_cli_does_not_read_sender_scope_aliases(self):
        raw = self.flat(); del raw['sender_id']; del raw['chat_type']
        raw.update(sender='ou_old', scope='group', id='om_old', target='oc_old')
        self.assertEqual(
            lark.event_meta(raw),
            {'id': 'om_test', 'target': 'oc_test', 'sender': None, 'scope': None, 'mentions': None},
        )

    def test_cli_requires_correct_type_and_string_ids(self):
        for raw in (None, [], 'text', {}, {'message_id': 'om_test', 'chat_id': 'oc_test'},
                    dict(self.flat(), type='other'), dict(self.flat(), message_id=42),
                    dict(self.flat(), chat_id='')):
            self.assertIsNone(lark.event_meta(raw))

    def test_explicit_bot_app_ignored_in_each_protocol(self):
        for kind in ('bot', 'app'):
            self.assertIsNone(lark.event_meta(dict(self.flat(), sender_type=kind)))
            raw = self.native(); raw['event']['sender']['sender_type'] = kind
            self.assertIsNone(lark.native_event_meta(raw))

    def test_native_parser_preserves_native_only_contract(self):
        self.assertEqual(
            lark.native_event_meta(self.native()),
            {
                'id': 'om_native',
                'target': 'oc_native',
                'sender': 'ou_native',
                'scope': 'group',
                'mentions': None,
            },
        )
        self.assertIsNone(lark.native_event_meta(self.flat()))
        self.assertIsNone(lark.native_event_meta({'id': 'om_old', 'target': 'oc_old'}))

    def test_cli_consume_checks_real_mention_ids_not_rendered_text(self):
        with patch.dict(lark._bot_ids, clear=True), \
             patch.object(lark, '_credential', return_value={'appId': 'app'}), \
             patch.object(lark, 'lark_api', return_value={'bot': {'open_id': 'ou_bot'}}) as info, \
             patch.object(lark.c, 'receive_raw_event', return_value={'delivered': 'agent'}) as receive:
            for mentions, scope, mode in [
                ([], 'group', None), ([], 'p2p', 'queue'),
                ([{'id': 'ou_other', 'name': 'bot'}], 'group', None),
                ([{'id': 'ou_other'}, {'id': 'ou_bot'}], 'group', 'steer'),
            ]:
                raw = dict(self.flat(), mentions=mentions, chat_type=scope, content='@bot @_user_1')
                result = lark.deliver_event('unused', {}, lark.MESSAGE_EVENT, raw, {})
                if mode is None:
                    self.assertIsNone(result)
                    receive.assert_not_called()
                else:
                    self.assertEqual(receive.call_args.kwargs['delivery'], mode)
                receive.reset_mock()
            info.assert_called_once()

    def test_cli_consume_resolves_native_mentions_when_event_omits_them(self):
        mentions = [{'id': 'ou_bot', 'id_type': 'open_id', 'key': '@_user_1', 'name': 'Union'}]
        config = {'baseURL': 'https://example'}
        with patch.object(lark, 'resolve_message_mentions', return_value=mentions) as lookup, \
             patch.object(lark, 'bot_open_id', return_value='ou_bot'), \
             patch.object(lark.c, 'receive_raw_event', return_value={'delivered': 'agent'}) as receive:
            result = lark.deliver_event('unused', config, lark.MESSAGE_EVENT, self.flat(), {})
        self.assertEqual(result, {'delivered': 'agent'})
        lookup.assert_called_once_with('unused', config, 'om_test')
        self.assertEqual(
            receive.call_args.kwargs,
            {'sender': 'ou_test', 'scope': 'p2p', 'delivery': 'steer', 'description': 'test inbound'},
        )

    def test_cli_consume_only_steers_when_native_mentions_include_bot(self):
        for mentions in ([], [{'id': 'ou_other', 'id_type': 'open_id', 'name': 'Union'}]):
            raw = dict(self.flat(), chat_type='group')
            with patch.object(lark, 'resolve_message_mentions', return_value=mentions), \
                 patch.object(lark, 'bot_open_id', return_value='ou_bot'), \
                 patch.object(lark.c, 'receive_raw_event') as receive:
                self.assertIsNone(lark.deliver_event('unused', {}, lark.MESSAGE_EVENT, raw, {}))
            receive.assert_not_called()

    def test_cli_consume_respects_explicit_empty_mentions(self):
        raw = dict(self.flat(), chat_type='group', mentions=[])
        with patch.object(lark, 'resolve_message_mentions') as lookup, \
             patch.object(lark.c, 'receive_raw_event') as receive:
            self.assertIsNone(lark.deliver_event('unused', {}, lark.MESSAGE_EVENT, raw, {}))
        lookup.assert_not_called()
        receive.assert_not_called()

    def test_cli_consume_mention_lookup_failure_falls_back_without_steer(self):
        raw = dict(self.flat(), chat_type='group')
        with patch.object(lark, 'resolve_message_mentions', side_effect=RuntimeError('api down')), \
             patch.object(lark.c, 'receive_raw_event') as receive, \
             patch('sys.stderr', new_callable=io.StringIO) as stderr:
            self.assertIsNone(lark.deliver_event('unused', {}, lark.MESSAGE_EVENT, raw, {}))
        receive.assert_not_called()
        self.assertIn('lark mention lookup failed for om_test', stderr.getvalue())

    def test_resolve_message_mentions_reads_native_api_payload(self):
        payload = {
            'code': 0,
            'data': {'items': [{'mentions': [{'id': 'ou_bot', 'id_type': 'open_id'}, 'ignored']}]},
        }
        config = {'baseURL': 'https://example'}
        with patch.object(lark, '_credential', return_value={'appId': 'app', 'appSecret': 'sec'}) as cred, \
             patch.object(lark, 'lark_api', return_value=payload) as api:
            self.assertEqual(
                lark.resolve_message_mentions('default', config, 'om_1'),
                [{'id': 'ou_bot', 'id_type': 'open_id'}],
            )
        cred.assert_called_once_with('default')
        api.assert_called_once_with(config, {'appId': 'app', 'appSecret': 'sec'}, '/im/v1/messages/om_1')

    def test_resolve_message_mentions_rejects_missing_payload(self):
        for payload in ({'code': 1, 'msg': 'denied'}, {'code': 0, 'data': {'items': []}}):
            with patch.object(lark, '_credential', return_value={}), \
                 patch.object(lark, 'lark_api', return_value=payload):
                with self.assertRaises(ValueError):
                    lark.resolve_message_mentions('default', {}, 'om_1')

    def test_receive_keeps_native_protocol_not_cli_fallback(self):
        raw = self.native(); state = {}
        with patch.object(lark.c, 'account_of', return_value=('default', {})), \
             patch.object(lark.c, 'receive_raw_event', return_value={'delivered': 'agent'}) as receive:
            self.assertEqual(lark.execute('receive', {'event': raw}, state, None), {'ignored': True})
            receive.assert_not_called()
            with self.assertRaises(ValueError):
                lark.execute('receive', self.flat(), state, None)

    def test_reaction_parser_accepts_only_user_v2_reaction(self):
        raw = self.reaction()
        self.assertEqual(lark.reaction_event_meta(raw), {
            'event_id': 'ev_reaction',
            'message_id': 'om_target',
            'sender': 'ou_reactor',
            'emoji_type': 'DONE',
        })
        invalid = [
            None,
            self.flat(),
            dict(raw, header={**raw['header'], 'event_type': 'im.message.receive_v1'}),
            {**raw, 'event': {**raw['event'], 'operator_type': 'app'}},
            {**raw, 'event': {**raw['event'], 'message_id': ''}},
            {**raw, 'event': {**raw['event'], 'reaction_type': {}}},
            {**raw, 'event': {**raw['event'], 'user_id': {}}},
            dict(raw, header={**raw['header'], 'event_id': ''}),
            {'type': 'im.message.reaction.created_v1', 'event_id': 'ev_old', 'message_id': 'om_old'},
        ]
        for row in invalid:
            self.assertIsNone(lark.reaction_event_meta(row), row)

    def test_reaction_chat_resolution_uses_account_cli_env(self):
        proc = subprocess.CompletedProcess(
            ['lark-cli'], 0, json.dumps({'code': 0, 'data': {'items': [{'chat_id': 'oc_target'}]}}), ''
        )
        config = {'cli': [sys.executable, 'fake-lark-cli'], 'cliEnv': {'HOME': '/account/home'}}
        with patch.object(lark, '_credential', return_value={'appId': 'cli_test', 'appSecret': 'sec_test'}), \
             patch.object(lark, 'ensure_lark_cli_store', return_value=(Path('/store/config'), Path('/store/home'))) as store, \
             patch.object(lark.subprocess, 'run', return_value=proc) as run:
            self.assertEqual(lark.resolve_message_chat('default', config, 'om_target'), 'oc_target')
        self.assertEqual(
            run.call_args.args[0],
            [sys.executable, 'fake-lark-cli', 'api', 'GET',
             '/open-apis/im/v1/messages/om_target', '--as', 'bot'],
        )
        self.assertEqual(store.call_args.args[1:], ('default', [sys.executable, 'fake-lark-cli'], {'HOME': '/account/home'}, 'cli_test', 'sec_test'))
        env = run.call_args.kwargs['env']
        self.assertEqual(env['HOME'], '/store/home')
        self.assertEqual(env['LARKSUITE_CLI_CONFIG_DIR'], '/store/config')
        self.assertEqual(env['LARK_CHANNEL'], '1')
        self.assertNotIn('LARKSUITE_CLI_APP_ID', env)
        self.assertNotIn('LARKSUITE_CLI_APP_SECRET', env)

    def test_reaction_chat_scope_resolution_maps_chat_mode(self):
        credential = {'appId': 'app', 'appSecret': 'secret'}
        for mode, expected in [('p2p', 'p2p'), ('group', 'group'), ('topic', 'group')]:
            with patch.object(lark, '_credential', return_value=credential), \
                 patch.object(lark, 'lark_api', return_value={'code': 0, 'data': {'chat_mode': mode}}) as api:
                self.assertEqual(lark.resolve_chat_scope('default', {}, 'oc_target'), expected)
            api.assert_called_once_with({}, credential, '/im/v1/chats/oc_target')
        with patch.object(lark, '_credential', return_value=credential), \
             patch.object(lark, 'lark_api', return_value={'code': 0, 'data': {}}):
            with self.assertRaises(ValueError):
                lark.resolve_chat_scope('default', {}, 'oc_target')

    def test_listener_ignores_old_formats_and_delivers_messages_and_reactions(self):
        raw = self.flat(); reaction = self.reaction(); processes = []; real_popen = subprocess.Popen
        def spawn(*args, **kwargs):
            proc = real_popen(*args, **kwargs); processes.append(proc); return proc
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'fake_cli.py'
            message_rows = [self.native(), self.native()['event'], {'id': 'om_old', 'target': 'oc_old'}, raw]
            reaction_rows = [
                {'type': 'im.message.reaction.created_v1', 'message_id': 'om_old'},
                reaction,
            ]
            script.write_text(
                'import json, sys\n'
                "key = sys.argv[3] if len(sys.argv) > 3 else ''\n"
                "print('[event] ready event_key=' + key, file=sys.stderr, flush=True)\n"
                f'rows = json.loads({json.dumps(message_rows)!r}) if key == {lark.MESSAGE_EVENT!r}'
                f' else json.loads({json.dumps(reaction_rows)!r})\n'
                'for row in rows:\n'
                '    print(json.dumps(row), flush=True)\n'
            )
            state = {'inbox': [], 'conversations': {}}
            config = {'cli': [sys.executable, str(script)]}
            try:
                with patch.object(lark.signal, 'signal'), patch.object(lark.subprocess, 'Popen', side_effect=spawn), \
                     patch.object(lark, '_credential', return_value={'appId': 'cli_t', 'appSecret': 'sec_t'}), \
                     patch.object(lark, 'ensure_lark_cli_store', return_value=(Path(directory) / 'store/config', Path(directory) / 'store/home')), \
                     patch.object(lark.c, 'load_state', return_value=state), \
                     patch.object(lark, 'resolve_message_chat', return_value='oc_reaction') as resolve, \
                     patch.object(lark, 'resolve_chat_scope', return_value='p2p') as resolve_scope, \
                     patch.object(lark, 'resolve_message_mentions', return_value=[]) as resolve_mentions, \
                     patch.object(lark.c, 'receive_raw_event', return_value={'delivered': 'agent'}) as receive, \
                     patch.object(lark.c, 'save_state') as save:
                    lark.listen_events('default', config)
                    self.assertEqual(len(processes), 2)
                    self.assertEqual(resolve.call_args.args[0], 'default')
                    self.assertEqual(resolve.call_args.args[2], 'om_target')
                    self.assertEqual(resolve_scope.call_args.args, ('default', config, 'oc_reaction'))
                    self.assertEqual(resolve_mentions.call_args.args, ('default', config, 'om_test'))
                    self.assertEqual(receive.call_count, 2)
                    standard = [c for c in receive.call_args_list if c.args[2] == 'om_test']
                    self.assertEqual(len(standard), 1)
                    self.assertEqual(standard[0].args, ('lark', 'default', 'om_test', 'oc_test', raw, state))
                    self.assertEqual(
                        standard[0].kwargs,
                        {'sender': 'ou_test', 'scope': 'p2p', 'delivery': 'queue', 'description': 'test inbound'},
                    )
                    reacted = [c for c in receive.call_args_list if c.args[2] == 'ev_reaction']
                    self.assertEqual(len(reacted), 1)
                    self.assertEqual(reacted[0].args, ('lark', 'default', 'ev_reaction', 'oc_reaction', reaction, state))
                    self.assertEqual(reacted[0].kwargs, {'sender': 'ou_reactor', 'scope': 'p2p', 'delivery': 'queue'})
                    self.assertEqual(save.call_count, 2)
                    for call in save.call_args_list:
                        self.assertEqual(call.args, (lark.PDIR, state))
            finally:
                for proc in processes:
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream: stream.close()

    def test_account_profile_fetches_bot_name_with_account_cli_env(self):
        proc = subprocess.CompletedProcess(
            ['lark-cli'], 0, json.dumps({'bot': {'app_name': '景湖小鱼仔'}}), ''
        )
        config = {'cli': [sys.executable, 'fake-lark-cli'], 'cliEnv': {'HOME': '/account/home'}}
        with patch.object(lark, '_credential', return_value={'appId': 'cli_test', 'appSecret': 'sec_test'}), \
             patch.object(lark, 'ensure_lark_cli_store', return_value=(Path('/store/config'), Path('/store/home'))), \
             patch.object(lark.subprocess, 'run', return_value=proc) as run:
            self.assertEqual(
                lark.account_profile('default', config),
                {'name': '景湖小鱼仔', 'title': '飞书:景湖小鱼仔'},
            )
        self.assertEqual(
            run.call_args.args[0],
            [sys.executable, 'fake-lark-cli', 'api', 'GET', '/open-apis/bot/v3/info', '--as', 'bot'],
        )
        env = run.call_args.kwargs['env']
        self.assertEqual(env['HOME'], '/store/home')
        self.assertEqual(env['LARKSUITE_CLI_CONFIG_DIR'], '/store/config')
        self.assertEqual(env['LARK_CHANNEL'], '1')
        self.assertNotIn('LARKSUITE_CLI_APP_ID', env)
        self.assertNotIn('LARKSUITE_CLI_APP_SECRET', env)

    def test_message_content_text_extracts_only_user_content(self):
        self.assertEqual(lark.message_content_text(self.flat()), 'test inbound')
        native = {
            'header': {'event_type': 'im.message.receive_v1'},
            'event': {'message': {
                'message_id': 'om_1', 'chat_id': 'oc_1', 'chat_type': 'p2p',
                'content': json.dumps({'text': '用户内容'}),
            }},
        }
        self.assertEqual(lark.message_content_text(native), '用户内容')
        self.assertEqual(lark.message_content_text({
            'content': json.dumps({'title': '标题', 'content': [[{'tag': 'text', 'text': '正文'}]]})
        }), '标题 正文')
        self.assertEqual(lark.message_content_text(self.reaction()), '')
        self.assertEqual(lark.message_content_text({'content': json.dumps({'file_key': 'file_123', 'id': 'om_1'})}), '')

    def test_webhook_preserves_native_message_and_challenge(self):
        mentioned = self.native()
        mentioned['event']['message']['message_id'] = 'om_mentioned'
        mentioned['event']['message']['mentions'] = [{'id': {'open_id': 'ou_self'}}]
        cases = [(self.native(), 'ignored'), (mentioned, 'delivered'), ({'challenge': 'challenge-test'}, 'challenge'),
                 (self.flat(), 'ignored')]
        replies = []
        class FakeServer:
            def __init__(self, address, handler): self.server_address = address; self.handler = handler
            def serve_forever(self):
                for raw, _ in cases:
                    body = json.dumps(raw).encode(); request = object.__new__(self.handler)
                    request.path = '/events'; request.headers = {'content-length': str(len(body))}
                    request.rfile = io.BytesIO(body); request.respond = lambda status, payload: replies.append((status, payload))
                    request.do_POST()
            def server_close(self): pass
        with patch.object(lark, 'ThreadingHTTPServer', FakeServer), patch.object(lark, '_credential', return_value={}), \
             patch.object(lark, 'bot_open_id', return_value='ou_self'), \
             patch.object(lark.c, 'load_state', return_value={}), \
             patch.object(lark.c, 'receive_raw_event', return_value={'delivered': 'agent'}) as receive, \
             patch.object(lark.c, 'save_state'):
            lark.webhook('default', {}, {})
        self.assertEqual(receive.call_count, 1)
        self.assertEqual([call.kwargs['delivery'] for call in receive.call_args_list], ['steer'])
        self.assertEqual(replies, [(200, {'ignored': True}), (200, {'delivered': 'agent'}),
                                  (200, {'challenge': 'challenge-test'}), (200, {'ignored': True})])

if __name__ == '__main__': unittest.main()
