import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_freehand.runtime import config, plugins
from multi_freehand.runtime.router import Router
from test_lark_events import lark
from test_qq_channel import qq, event


def delivery_md(rules):
    lines = ["| peer | sender | mode |", "| --- | --- | --- |"]
    for peer, entries in rules.items():
        for sender, mode in entries.items():
            lines.append(f"| {peer} | {sender} | {mode} |")
    return "\n".join(lines) + "\n"


class DeliveryListTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, MULTI_FREEHAND_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        plugins.install_bin_shims(self.home)
        self.router = Router(self.home)
        self.addCleanup(self.router.close)

    def create(self, channel):
        with patch.object(plugins, 'account_info', return_value=None):
            chat = self.router.create_chat(channel, 'main')
        return config.agent_file(self.home, chat['id']).parent

    def test_create_and_restart_preserve_channel_specific_files(self):
        for channel, other in [('qq', 'lark'), ('lark', 'qq'), ('local', 'qq')]:
            folder = self.create(channel)
            path = folder / 'delivery.md'
            recent = config.state_dir(self.home, folder.name) / 'recent-sends.json'
            self.assertIn('| peer | sender | mode |', path.read_text())
            self.assertEqual(json.loads(recent.read_text()), {'sent': {}})
            self.assertFalse((folder / other / 'delivery.md').exists())
            self.assertFalse((folder / 'recent-sends.json').exists())
            self.assertFalse((config.state_dir(self.home, folder.name) / 'delivery.md').exists())
            self.assertFalse((folder / channel).exists())
            self.assertFalse((config.state_dir(self.home, folder.name) / channel).exists())
            self.assertTrue((folder / 'current.md').is_file())
            task = self.router.create_task("agent:" + folder.name)
            for root in (config.agent_dir, config.state_dir):
                for plugin in ('lark', 'qq', 'bili'):
                    self.assertFalse((root(self.home, task['id']) / plugin).exists())
            if channel == 'qq':
                path.write_text(delivery_md({'g': {'u': 'none'}}))
                saved = path
            else:
                path.unlink()  # simulate a Chat created before lists existed
        self.router.start()
        self.assertIn('| g | u | none |', saved.read_text())
        self.assertIn('| peer | sender | mode |', path.read_text())

    def test_both_plugins_reload_list_before_mention_and_drop_before_routing(self):
        for channel in ('qq', 'lark'):
            with self.subTest(channel=channel):
                path = self.create(channel) / 'delivery.md'
                if channel == 'qq':
                    raw = event('GROUP_AT_MESSAGE_CREATE')
                    peer, sender = 'group_test', 'member_test'
                else:
                    peer, sender = 'oc_group', 'ou_author'
                    raw = {'event': {'message': {'chat_id': peer, 'message_id': 'om_1', 'chat_type': 'group',
                                                   'mentions': [{'id': {'open_id': 'ou_bot'}}]},
                                     'sender': {'sender_id': {'open_id': sender}}}}
                mod = qq if channel == 'qq' else lark
                with patch.object(mod.c, 'account_of', return_value=('main', {})), \
                     patch.object(mod.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
                    for mode in ('queue', 'none', 'steer', 'remind'):
                        path.write_text(delivery_md({peer: {sender: mode}}))
                        state = {}
                        mod.execute('receive', {'event': raw}, state, None)
                        if mode == 'none':
                            route.assert_not_called()
                            self.assertNotIn('inbox', state)
                        else:
                            expected = {'delivery': mode}
                            if channel == 'qq':
                                expected['description'] = 'test inbound'
                            route.assert_called_once_with(channel, 'main', peer, raw, **expected)
                        route.reset_mock()

    def test_lark_group_default_remind_then_queue_then_none_over_time(self):
        folder = self.create('lark')
        lark.c.save_state(lark.PDIR, {
            'version': 1,
            'inbox': [],
            'outbox': [],
            'conversations': {
                'main:oc_group': {
                    'account': 'main',
                    'target': 'oc_group',
                    'sender': 'ou_author',
                    'scope': 'group',
                    'lastAt': 1,
                },
            },
            'cursors': {},
        })
        message = {
            'type': 'im.message.receive_v1',
            'message_id': 'om_1',
            'chat_id': 'oc_group',
            'chat_type': 'group',
            'sender_id': 'ou_author',
        }
        base = 10_000_000
        with patch.object(lark.c, 'now_ms', return_value=base), \
             patch.object(lark, '_send_one', return_value={'sent': True, 'messageId': 'om_sent'}) as send_one, \
             patch.object(lark.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            self.assertTrue(lark.send('main', {}, 'oc_group', {'text': 'hello'})['sent'])
            send_one.assert_called_once()
            recent = json.loads((config.state_dir(self.home, folder.name) / 'recent-sends.json').read_text())
            self.assertEqual(recent, {'sent': {'ou_author': base}})
            self.assertFalse((self.home / "states" / "plugins" / "lark" / 'recent-sends.json').exists())
            self.assertEqual(lark.deliver_event('main', {}, lark.MESSAGE_EVENT, message, {}), {'id': 'turn'})
            route.assert_called_once_with('lark', 'main', 'oc_group', message, delivery='remind')
            route.reset_mock()
            other = {**message, 'message_id': 'om_2', 'sender_id': 'ou_other'}
            self.assertIsNone(lark.deliver_event('main', {}, lark.MESSAGE_EVENT, other, {}))
            route.assert_not_called()
            with patch.object(lark.c, 'now_ms', return_value=base + lark.REMIND_SEND_MS + 1):
                self.assertEqual(lark.deliver_event('main', {}, lark.MESSAGE_EVENT, message, {}), {'id': 'turn'})
                route.assert_called_once_with('lark', 'main', 'oc_group', message, delivery='queue')
            route.reset_mock()
            with patch.object(lark.c, 'now_ms', return_value=base + lark.RECENT_SEND_MS + 1):
                self.assertIsNone(lark.deliver_event('main', {}, lark.MESSAGE_EVENT, message, {}))
            route.assert_not_called()

    def test_lark_direct_default_queue_and_remind_within_one_hour(self):
        folder = self.create('lark')
        recent = config.state_dir(self.home, folder.name) / 'recent-sends.json'
        message = {
            'type': 'im.message.receive_v1',
            'message_id': 'om_dm',
            'chat_id': 'oc_dm',
            'chat_type': 'p2p',
            'sender_id': 'ou_author',
        }
        base = 10_000_000
        with patch.object(lark.c, 'now_ms', return_value=base), \
             patch.object(lark.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            self.assertEqual(lark.deliver_event('main', {}, lark.MESSAGE_EVENT, message, {}), {'id': 'turn'})
            route.assert_called_once_with('lark', 'main', 'oc_dm', message, delivery='queue')
            route.reset_mock()
            recent.write_text(json.dumps({'sent': {'ou_author': base}}))
            self.assertEqual(lark.deliver_event('main', {}, lark.MESSAGE_EVENT, message, {}), {'id': 'turn'})
            route.assert_called_once_with('lark', 'main', 'oc_dm', message, delivery='remind')
            route.reset_mock()
        with patch.object(lark.c, 'now_ms', return_value=base + lark.REMIND_SEND_MS + 1), \
             patch.object(lark.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            self.assertEqual(lark.deliver_event('main', {}, lark.MESSAGE_EVENT, message, {}), {'id': 'turn'})
            route.assert_called_once_with('lark', 'main', 'oc_dm', message, delivery='queue')

    def test_lark_reaction_follows_sender_rules_and_message_defaults(self):
        folder = self.create('lark')
        path = folder / 'delivery.md'
        recent = config.state_dir(self.home, folder.name) / 'recent-sends.json'
        raw = {
            'schema': '2.0',
            'header': {'event_id': 'ev_reaction', 'event_type': 'im.message.reaction.created_v1'},
            'event': {
                'message_id': 'om_target',
                'operator_type': 'user',
                'reaction_type': {'emoji_type': 'DONE'},
                'user_id': {'open_id': 'ou_reactor'},
            },
        }
        with patch.object(lark, 'resolve_message_chat', return_value='oc_group'), \
             patch.object(lark, 'resolve_chat_scope', return_value='p2p'), \
             patch.object(lark.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            for rules, mode in [
                ({}, 'queue'),
                ({'oc_group': {'ou_reactor': 'remind'}}, 'remind'),
                ({'oc_group': {'ou_reactor': 'steer'}}, 'steer'),
                ({'oc_group': {'ou_reactor': 'none'}}, None),
            ]:
                path.write_text(delivery_md(rules))
                state = {}
                result = lark.deliver_event('main', {}, lark.REACTION_EVENT, raw, state)
                if mode is None:
                    self.assertEqual(result, None)
                    route.assert_not_called()
                    self.assertNotIn('inbox', state)
                else:
                    route.assert_called_once_with('lark', 'main', 'oc_group', raw, delivery=mode)
                route.reset_mock()
        path.write_text('{}')
        base = 10_000_000
        with patch.object(lark, 'resolve_message_chat', return_value='oc_group'), \
             patch.object(lark.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            for scope, sent_at, now, mode in [
                ('group', None, base, None),
                ('group', base, base, 'remind'),
                ('group', base, base + lark.REMIND_SEND_MS + 1, 'queue'),
                ('group', base, base + lark.RECENT_SEND_MS + 1, None),
                ('p2p', None, base, 'queue'),
                ('p2p', base, base, 'remind'),
                ('p2p', base, base + lark.REMIND_SEND_MS + 1, 'queue'),
            ]:
                if sent_at is None:
                    recent.unlink(missing_ok=True)
                else:
                    recent.write_text(json.dumps({'sent': {'ou_reactor': sent_at}}))
                with patch.object(lark, 'resolve_chat_scope', return_value=scope), \
                     patch.object(lark.c, 'now_ms', return_value=now):
                    result = lark.deliver_event('main', {}, lark.REACTION_EVENT, raw, {})
                if mode is None:
                    self.assertIsNone(result)
                    route.assert_not_called()
                else:
                    self.assertEqual(result, {'id': 'turn'})
                    route.assert_called_once_with('lark', 'main', 'oc_group', raw, delivery=mode)
                route.reset_mock()

    def test_qq_group_default_remind_then_queue_then_none_over_time(self):
        folder = self.create('qq')
        qq.c.save_state(qq.PDIR, {
            'version': 1,
            'inbox': [],
            'outbox': [],
            'conversations': {
                'main:group_test': {
                    'account': 'main',
                    'target': 'group_test',
                    'sender': 'member_test',
                    'scope': 'group',
                    'lastAt': 1,
                },
            },
            'cursors': {},
        })
        raw = event('GROUP_MESSAGE_CREATE')
        base = 10_000_000
        with patch.object(qq.c, 'now_ms', return_value=base), \
             patch.object(qq, 'api', return_value={'id': 'sent_msg'}) as api, \
             patch.object(qq.c, 'account_of', return_value=('main', {})), \
             patch.object(qq.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            self.assertTrue(qq.send('main', {}, 'group_test', {'text': 'hello'})['sent'])
            api.assert_called_once()
            recent = json.loads((config.state_dir(self.home, folder.name) / 'recent-sends.json').read_text())
            self.assertEqual(recent, {'sent': {'member_test': base}})
            self.assertFalse((folder / 'recent-sends.json').exists())
            self.assertEqual(qq.execute('receive', {'event': raw}, {}, None), {'id': 'turn'})
            route.assert_called_once_with(
                'qq', 'main', 'group_test', raw, delivery='remind', description='test inbound'
            )
            route.reset_mock()
            other = event('GROUP_MESSAGE_CREATE')
            other['d']['id'] = 'msg_other'
            other['d']['author'] = {'member_openid': 'member_other'}
            self.assertEqual(qq.execute('receive', {'event': other}, {}, None), {'ignored': True})
            route.assert_not_called()
            quoted = event('GROUP_AT_MESSAGE_CREATE')
            quoted['d']['id'] = 'msg_at'
            self.assertEqual(qq.execute('receive', {'event': quoted}, {}, None), {'id': 'turn'})
            route.assert_called_once_with(
                'qq', 'main', 'group_test', quoted, delivery='steer', description='test inbound'
            )
            route.reset_mock()
            (folder / 'delivery.md').write_text(delivery_md({'group_test': {'member_test': 'none'}}))
            self.assertEqual(qq.execute('receive', {'event': raw}, {}, None), {'ignored': True})
            route.assert_not_called()
            (folder / 'delivery.md').write_text(delivery_md({}))
            with patch.object(qq.c, 'now_ms', return_value=base + qq.REMIND_SEND_MS + 1):
                self.assertEqual(qq.execute('receive', {'event': raw}, {}, None), {'id': 'turn'})
                route.assert_called_once_with(
                    'qq', 'main', 'group_test', raw, delivery='queue', description='test inbound'
                )
            route.reset_mock()
            with patch.object(qq.c, 'now_ms', return_value=base + qq.RECENT_SEND_MS + 1):
                self.assertEqual(qq.execute('receive', {'event': raw}, {}, None), {'ignored': True})
            route.assert_not_called()

    def test_qq_direct_default_queue_and_remind_within_one_hour(self):
        folder = self.create('qq')
        recent = config.state_dir(self.home, folder.name) / 'recent-sends.json'
        raw = event('C2C_MESSAGE_CREATE')
        base = 10_000_000
        with patch.object(qq.c, 'now_ms', return_value=base), \
             patch.object(qq.c, 'account_of', return_value=('main', {})), \
             patch.object(qq.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            self.assertEqual(qq.execute('receive', {'event': raw}, {}, None), {'id': 'turn'})
            route.assert_called_once_with(
                'qq', 'main', 'user_test', raw, delivery='queue', description='test inbound'
            )
            route.reset_mock()
            recent.write_text(json.dumps({'sent': {'user_test': base}}))
            self.assertEqual(qq.execute('receive', {'event': raw}, {}, None), {'id': 'turn'})
            route.assert_called_once_with(
                'qq', 'main', 'user_test', raw, delivery='remind', description='test inbound'
            )
            route.reset_mock()
        with patch.object(qq.c, 'now_ms', return_value=base + qq.REMIND_SEND_MS + 1), \
             patch.object(qq.c, 'account_of', return_value=('main', {})), \
             patch.object(qq.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            self.assertEqual(qq.execute('receive', {'event': raw}, {}, None), {'id': 'turn'})
            route.assert_called_once_with(
                'qq', 'main', 'user_test', raw, delivery='queue', description='test inbound'
            )

    def test_qq_rule_is_confined_to_conversation_and_account(self):
        path = self.create('qq') / 'delivery.md'
        state = {}
        raw = event('GROUP_MESSAGE_CREATE')
        with patch.object(qq.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
            for account, rules, mode in [
                ('main', {'group_test': {'member_test': 'steer'}}, 'steer'),
                ('main', {'other_group': {'member_test': 'steer'}}, None),
                ('other', {'group_test': {'member_test': 'steer'}}, None),
                ('main', {}, None),
            ]:
                path.write_text(delivery_md(rules))
                with patch.object(qq.c, 'account_of', return_value=(account, {})):
                    result = qq.execute('receive', {'event': raw}, state.copy(), None)
                if mode:
                    self.assertEqual(route.call_args.kwargs['delivery'], mode)
                else:
                    self.assertEqual(result, {'ignored': True})
                    route.assert_not_called()
                route.reset_mock()

    def test_raw_inbound_messages_are_archived_including_none(self):
        for channel in ('qq', 'lark'):
            with self.subTest(channel=channel):
                folder = self.create(channel)
                rules_path = folder / 'delivery.md'
                archive_path = config.state_dir(self.home, folder.name) / 'messages.jsonl'
                mod = qq if channel == 'qq' else lark
                if channel == 'qq':
                    peer, sender, scope = 'group_test', 'member_test', 'group'

                    def raw_event(message_id):
                        row = event('GROUP_MESSAGE_CREATE')
                        row['d']['id'] = message_id
                        return row

                    def receive(raw):
                        return qq.execute('receive', {'account': 'main', 'event': raw}, {}, None)
                else:
                    peer, sender, scope = 'oc_group', 'ou_author', 'group'

                    def raw_event(message_id):
                        return {'type': 'im.message.receive_v1', 'message_id': message_id, 'chat_id': peer,
                                'chat_type': scope, 'sender_id': sender, 'content': 'hello'}

                    def receive(raw):
                        return lark.deliver_event('main', {}, lark.MESSAGE_EVENT, raw, {})
                with patch.object(mod.c, 'account_of', return_value=('main', {})), \
                     patch.object(mod.c, 'ensure_chat_receive', return_value={'id': 'turn'}) as route:
                    default_none = raw_event('m1')
                    expected_none = {'ignored': True} if channel == 'qq' else None
                    self.assertEqual(receive(default_none), expected_none)
                    route.assert_not_called()
                    rules_path.write_text(delivery_md({peer: {sender: 'queue'}}))
                    delivered = raw_event('m2')
                    self.assertEqual(receive(delivered), {'id': 'turn'})
                    route.assert_called_once_with(
                        channel, 'main', peer, delivered, delivery='queue',
                        description='test inbound' if channel == 'qq' else 'hello',
                    )
                    route.reset_mock()
                    rules_path.write_text(delivery_md({peer: {sender: 'none'}}))
                    explicit_none = raw_event('m3')
                    self.assertEqual(receive(explicit_none), expected_none)
                    route.assert_not_called()
                records = [json.loads(line) for line in archive_path.read_text(encoding='utf-8').splitlines()]
                self.assertEqual([record['delivery'] for record in records], ['none', 'queue', 'none'])
                self.assertEqual([record['id'] for record in records], ['m1', 'm2', 'm3'])
                for record, raw in zip(records, [default_none, delivered, explicit_none]):
                    self.assertIsInstance(record['at'], int)
                    self.assertEqual(record['account'], 'main')
                    self.assertEqual(record['peer'], peer)
                    self.assertEqual(record['sender'], sender)
                    self.assertEqual(record['scope'], scope)
                    self.assertEqual(record['raw'], raw)
                self.assertFalse((folder / 'messages.jsonl').exists())

    def test_first_inbound_message_is_archived_after_chat_is_created(self):
        created = []

        def ensure_chat(*args, **kwargs):
            with patch.object(plugins, 'account_info', return_value=None):
                created.append(self.router.create_chat('lark', 'fresh'))
            return {'id': 'turn'}

        raw = {'type': 'im.message.receive_v1', 'message_id': 'om_first', 'chat_id': 'oc_fresh',
               'chat_type': 'p2p', 'sender_id': 'ou_fresh', 'content': 'hello'}
        with patch.object(lark.c, 'ensure_chat_receive', side_effect=ensure_chat):
            self.assertEqual(lark.deliver_event('fresh', {}, lark.MESSAGE_EVENT, raw, {}), {'id': 'turn'})
        self.assertEqual(len(created), 1)
        archive_path = config.state_dir(self.home, created[0]['id']) / 'messages.jsonl'
        records = [json.loads(line) for line in archive_path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['id'], 'om_first')
        self.assertEqual(records[0]['delivery'], 'queue')
        self.assertEqual(records[0]['raw'], raw)

    def test_archive_discards_records_older_than_one_day(self):
        folder = self.create('qq')
        path = config.state_dir(self.home, folder.name) / 'messages.jsonl'
        meta = {'id': 'm1', 'target': 'group_test', 'sender': 'member_test', 'scope': 'group'}
        base = 1_700_000_000_000
        with patch.object(qq.c, 'now_ms', return_value=base):
            result = qq.delivery.archive('qq', 'main', meta, {'raw': 1}, 'none')
        self.assertEqual(result.resolve(), path.resolve())
        with patch.object(qq.c, 'now_ms', return_value=base + 1000):
            qq.delivery.archive('qq', 'main', {**meta, 'id': 'm2'}, {'raw': 2}, 'queue')
        with path.open('a', encoding='utf-8') as out:
            out.write('not json\n')
        with patch.object(qq.c, 'now_ms', return_value=base + qq.delivery.MESSAGE_TTL_MS + 1):
            qq.delivery.archive('qq', 'main', {**meta, 'id': 'm3'}, {'raw': 3}, 'none')
        records = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([record['id'] for record in records], ['m2', 'm3'])
        self.assertEqual([record['delivery'] for record in records], ['queue', 'none'])
        self.assertEqual([record['raw'] for record in records], [{'raw': 2}, {'raw': 3}])
        self.assertEqual(records[1]['at'], base + qq.delivery.MESSAGE_TTL_MS + 1)

    def test_local_receive_archives_raw_message(self):
        folder = self.create('local')
        state_folder = config.state_dir(self.home, folder.name)
        with patch.object(self.router, "send", return_value={"id": "turn"}):
            self.router.receive_external("local", "main", peer="alice", text="hello")
        archive_path = state_folder / 'messages.jsonl'
        records = [json.loads(line) for line in archive_path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['peer'], 'alice')
        self.assertEqual(records[0]['sender'], 'alice')
        self.assertEqual(records[0]['delivery'], 'remind')
        self.assertEqual(records[0]['raw'], {'text': 'hello'})
