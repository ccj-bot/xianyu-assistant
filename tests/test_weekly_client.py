"""Offline weekly transport, provider normalization, and config-scope boundaries.

The only socket is an in-memory recorder; no endpoint, account, or gameplay
request is contacted. Packet signing and X/LX framing use the real send path.
"""
from __future__ import annotations

from collections import UserDict
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dream_session import DreamClient
from game_client import GameClient, GameError
from protocol import decode, wire_decode
from rewards_config import verify_runtime_config
from session_hub import SessionHub
from weekly_client import COMMANDS, DreamWeeklyClient, WeeklyClient, weekly_client
from weekly_events import plan_weekly_events
from weekly_task import candidate_config, weekly_options


PROVIDERS = ('cs', 'wushuang', 'dream')
NOW = 1792806123000
START = 1792339200000
END = 1792944000000
TOKEN = 'OFFLINE-WEEKLY-PACKET-FIXTURE'


def credentials(provider='cs'):
    raw = {'sessionProvider': provider, 'url': 'wss://weekly.example.org/agent',
           'roleToken': TOKEN, 'serverId': 1}
    if provider == 'dream':
        raw['clientVersion'] = '202607141130'
    return SessionHub()._client_credentials(raw)


def config(provider='cs', server_id=1):
    return {'provider': provider, 'serverId': server_id, 'current': True,
            'version': 'offline-weekly-v1', 'source': 'offline source fixture',
            'tables': {'ConstantConf': {'recruitTicketId': 1001}},
            'sourceEvidence': {'kind': 'offline-only'}}


def recruit_plan(candidate, provider='cs', server_id=1):
    """A minimal independent same-account fixture, not a live account copy."""
    progress = {'rounds': 1, 'num': 0, 'complete': {}}
    if provider != 'wushuang':
        progress['openTime'] = START // 1000 if provider == 'dream' else START
    return plan_weekly_events(
        {'role': {'roleId': 9001, 'serverId': server_id, 'expireItems': {},
                  'items': {'1001': {'itemId': 1001, 'quantity': 100}}}},
        {'activity': {'activity': [{'id': 77, 'type': 1, 'openTime': START, 'endTime': END,
                                    'data': {'rounds': 4, 'rewards': [{'num': 50}, {'num': 400}]}}],
                      'myTotalInfo': {'77': progress}}},
        candidate, provider=provider, server_time_ms=NOW,
        expected_role_id='9001', expected_server_id=server_id, event_types=(1,))


class FixtureStore:
    """Deliberately returns references so candidate selection must isolate them."""
    def __init__(self, values=None):
        self.values = values or {}
        self.keys = []

    def setting(self, key):
        self.keys.append(key)
        return self.values.get(key)


class OfflineSocket:
    closed = False

    def __init__(self, client):
        self.client = client
        self.frames = []
        self.envelopes = []

    async def send_bytes(self, raw):
        envelope = wire_decode(raw)
        self.frames.append(raw)
        self.envelopes.append(envelope)
        self.client.pending[envelope['seq']].set_result({'code': 0, 'body': {'fixtureReply': True}})


class WeeklyTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_whitelist_and_client_classes_for_each_provider(self):
        expected = {'role_getroleinfo', 'activity_get', 'system_getdatabundlever',
                    'hero_recruit', 'item_openbox'}
        self.assertEqual(COMMANDS, expected)
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                client = weekly_client(credentials(provider))
                self.assertIs(type(client), DreamWeeklyClient if provider == 'dream' else WeeklyClient)
                self.assertEqual(client.allowed_commands, expected)
                if provider == 'dream':
                    self.assertIsInstance(client, DreamClient)
                self.assertIsNone(client.ws)
                self.assertIsNone(client.session)

    async def test_real_packets_preserve_provider_framing_and_dream_signature(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                client = SessionHub().weekly_client(credentials(provider))
                socket = OfflineSocket(client)
                client.ws = socket
                client.tasks = [SimpleNamespace(done=lambda: False)]
                params = client.credentials['roleParams']
                calls = [('role_getroleinfo', params), ('activity_get', {}),
                         ('system_getdatabundlever', {'isAudit': False})]
                calls += [('hero_recruit', {'recruitNumber': n, 'recruitType': 1, 'byClub': False})
                          for n in (1, 10)]
                calls += [('item_openbox', {'itemId': box, 'number': n})
                          for box in range(2001, 2005) for n in range(1, 11)]
                for command, body in calls:
                    self.assertEqual(await client.request(command, body), {'fixtureReply': True})
                    envelope = socket.envelopes[-1]
                    self.assertEqual(envelope['cmd'], command)
                    self.assertEqual(decode(envelope['body']), body)
                    self.assertTrue(socket.frames[-1].startswith(b'pl' if provider == 'wushuang' else b'px'))
                    if provider == 'dream':
                        body_digest = hashlib.md5(envelope['body']).hexdigest()
                        text = (TOKEN + '|' + command + '|' + str(envelope['seq']) + '|'
                                + str(envelope['time']) + '|' + body_digest
                                + '|xianyu-ws-packet-sign-v1')
                        self.assertEqual(envelope['sign'], hashlib.md5(text.encode()).hexdigest())
                    else:
                        self.assertNotIn('sign', envelope)
                self.assertEqual(len(socket.frames), len(calls))
                self.assertEqual(client.pending, {})
                self.assertIsNone(client.session)

    async def test_role_reads_require_exact_normalized_fields_and_types(self):
        with patch.object(GameClient, 'request', autospec=True, return_value={}) as wire:
            for provider in PROVIDERS:
                client = weekly_client(credentials(provider))
                correct = client.credentials['roleParams']
                await client.request('role_getroleinfo', deepcopy(correct))
                wire.assert_awaited_with(client, 'role_getroleinfo', correct)
                wire.reset_mock()
                await client.request('role_getroleinfo')
                wire.assert_awaited_once_with(client, 'role_getroleinfo', correct)
                wire.reset_mock()
                invalid = [False, [], UserDict(correct), {},
                           {**correct, 'platform': 'other'},
                           {**correct, 'platformExt': 'h5' if provider != 'wushuang' else 'mix'},
                           {**correct, 'inviteUid': False}, {**correct, 'inviteUid': True},
                           {**correct, 'inviteUid': 0.0}, {**correct, 'scene': 0},
                           {**correct, 'clientVersion': 'other-version'},
                           {**correct, 'clientVersion': True},
                           {**correct, 'createRole': True}]
                missing = deepcopy(correct)
                missing.pop('scene')
                invalid.append(missing)
                for params in invalid:
                    with self.subTest(provider=provider, params=params):
                        with self.assertRaises(GameError):
                            await client.request('role_getroleinfo', params)
                wire.assert_not_awaited()

    async def test_activity_and_version_reads_reject_extra_or_bool_values(self):
        invalid = [('activity_get', None), ('activity_get', False), ('activity_get', []),
                   ('activity_get', UserDict()), ('activity_get', {'activityId': 77}),
                   ('system_getdatabundlever', None), ('system_getdatabundlever', {}),
                   ('system_getdatabundlever', {'isAudit': True}),
                   ('system_getdatabundlever', {'isAudit': 0}),
                   ('system_getdatabundlever', {'isAudit': None}),
                   ('system_getdatabundlever', {'isAudit': 'false'}),
                   ('system_getdatabundlever', {'isAudit': False, 'serverId': 1})]
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = weekly_client(credentials(provider))
                for command, params in invalid:
                    with self.subTest(provider=provider, command=command, params=params):
                        with self.assertRaises(GameError):
                            await client.request(command, params)
            wire.assert_not_awaited()

    async def test_only_one_or_ten_ticket_recruits_can_reach_transport(self):
        base = {'recruitNumber': 10, 'recruitType': 1, 'byClub': False}
        invalid = [None, {}, UserDict(base), {**base, 'extra': 1}]
        invalid += [{**base, 'recruitNumber': n} for n in (True, False, 0, -1, 2, 9, 11, 100, '10', 10.0)]
        invalid += [{**base, 'recruitType': n} for n in (True, False, 0, 2, 3, '1', 1.0)]
        invalid += [{**base, 'byClub': v} for v in (True, 0, 1, 'false', None)]
        for missing in base:
            invalid.append({key: value for key, value in base.items() if key != missing})
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = weekly_client(credentials(provider))
                for params in invalid:
                    with self.subTest(provider=provider, params=params):
                        with self.assertRaises(GameError):
                            await client.request('hero_recruit', params)
            wire.assert_not_awaited()

    async def test_boxes_reject_wrong_ids_large_batches_and_non_integer_counts(self):
        base = {'itemId': 2001, 'number': 1}
        invalid = [None, {}, UserDict(base), {**base, 'buy': True}, {'number': 1}, {'itemId': 2001}]
        invalid += [{**base, 'itemId': v} for v in (True, False, 0, 2000, 2005, 2006, '2001', 2001.0)]
        invalid += [{**base, 'number': v} for v in (True, False, 0, -1, 11, 100, '1', 1.0)]
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = weekly_client(credentials(provider))
                for params in invalid:
                    with self.subTest(provider=provider, params=params):
                        with self.assertRaises(GameError):
                            await client.request('item_openbox', params)
            wire.assert_not_awaited()

    async def test_purchase_choice_claim_and_unrelated_commands_never_reach_transport(self):
        denied = [('activity_claimweekactreward', {'typ': 1, 'selectRewardsMap': {'0': 1}}),
                  ('activity_reward', {'activityId': 77, 'index': 0}),
                  ('activity_buystoregoods', {'activityId': 77, 'goodsIndex': 0, 'buyNum': 1}),
                  ('shop_buy', {'goodsId': 1, 'number': 1}), ('charge_createorder', {}),
                  ('card_buy', {'cardId': 4001}), ('discount_claimreward', {'discountId': 1}),
                  ('item_openpack', {'itemId': 2001, 'number': 1}), ('hero_selectclub', {'club': 1}),
                  ('system_buygold', {'buyNum': 1}), ('salt_accelerate', {})]
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = weekly_client(credentials(provider))
                for command, params in denied:
                    with self.subTest(provider=provider, command=command):
                        with self.assertRaises(GameError):
                            await client.request(command, params)
            wire.assert_not_awaited()

    async def test_unknown_provider_is_rejected_before_any_connection(self):
        for provider in ('unknown', 'CS', True, False, 0, 1):
            with self.subTest(provider=provider):
                with self.assertRaises(GameError):
                    weekly_client({'sessionProvider': provider})

    async def test_session_hub_normalizes_without_mutating_stored_credentials(self):
        for provider in PROVIDERS:
            raw = {'sessionProvider': provider, 'url': 'wss://weekly.example.org/agent',
                   'roleToken': TOKEN, 'encoding': 'wrong-stored-value',
                   'signing': provider != 'dream', 'extras': {'lang': 'chinese'},
                   'roleParams': {'clientVersion': 'stored-fixture-version'}}
            before = deepcopy(raw)
            hub = SessionHub()
            client = hub.weekly_client(raw)
            self.assertEqual(raw, before)
            self.assertEqual(client.credentials['sessionProvider'], provider)
            self.assertEqual(client.credentials['encoding'], 'lx' if provider == 'wushuang' else 'x')
            self.assertIs(client.credentials['signing'], provider == 'dream')
            expected_params = {'platform': 'hortor', 'platformExt': 'h5' if provider == 'wushuang' else 'mix',
                               'inviteUid': 0, 'scene': '', 'clientVersion': 'stored-fixture-version'}
            self.assertEqual(client.credentials['roleParams'], expected_params)
            if provider == 'dream':
                self.assertEqual(client.credentials['clientVersion'], 'stored-fixture-version')
            client.credentials['roleParams']['scene'] = 'caller mutation'
            client.credentials['extras']['lang'] = 'caller mutation'
            self.assertEqual(raw, before)
        self.assertEqual(SessionHub().weekly_client({'roleToken': TOKEN}).credentials['sessionProvider'], 'cs')

    async def test_hub_rejects_conflicting_role_metadata_before_client_creation(self):
        for provider in PROVIDERS:
            for stored in ({'inviteUid': False}, {'platform': 'other'},
                           {'platformExt': 'h5' if provider != 'wushuang' else 'mix'},
                           {'clientVersion': True}):
                with self.subTest(provider=provider, stored=stored):
                    with self.assertRaises(GameError):
                        SessionHub().weekly_client({'sessionProvider': provider,
                                                    'roleToken': TOKEN, 'roleParams': stored})


class WeeklyOptionsTest(unittest.TestCase):
    def test_defaults_and_valid_boundaries_are_explicit_and_detached(self):
        first = weekly_options({})
        self.assertEqual(first, {'eventTypes': [1, 2], 'targetRounds': None, 'maxActions': 5000})
        first['eventTypes'].clear()
        self.assertEqual(weekly_options({})['eventTypes'], [1, 2])
        for events in ([1], [2], [1, 2], [2, 1]):
            for rounds, limit in ((None, 1), (1, 5000), (1000, 1)):
                raw = {'eventTypes': list(events), 'targetRounds': rounds, 'maxActions': limit}
                before = deepcopy(raw)
                normalized = weekly_options(raw)
                self.assertEqual(normalized, before)
                normalized['eventTypes'].clear()
                self.assertEqual(raw, before)

    def test_invalid_types_duplicates_and_unbounded_options_are_rejected(self):
        invalid = [None, False, [], UserDict(), {'spendAll': True},
                   {'eventTypes': None}, {'eventTypes': []}, {'eventTypes': (1,)},
                   {'eventTypes': '1'}, {'eventTypes': [1, 1]}, {'eventTypes': [1, 2, 1]}]
        invalid += [{'eventTypes': [v]} for v in (True, False, 0, 3, '1', 1.0)]
        invalid += [{'targetRounds': v} for v in (True, False, 0, -1, 1001, '1', 1.0, [])]
        invalid += [{'maxActions': v} for v in (True, False, 0, -1, 5001, '1', 1.0, None)]
        for options in invalid:
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    weekly_options(options)


class WeeklyCandidateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'weekly.json'
        self.path.write_text(json.dumps({'configurations': [config(p) for p in PROVIDERS]}), encoding='utf8')
        self.path_patch = patch('weekly_task.CONFIG_PATH', self.path)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def write(self, rows):
        self.path.write_text(json.dumps({'configurations': rows}), encoding='utf8')

    def test_file_candidates_are_exact_provider_and_server_scoped(self):
        store = FixtureStore()
        for provider in PROVIDERS:
            selected = candidate_config(store, provider, 1)
            self.assertEqual(selected, config(provider))
            self.assertIsNone(candidate_config(store, provider, 2))
            self.assertIn('weeklyConfig:' + provider + ':1', store.keys)

    def test_invalid_scope_inputs_cannot_alias_a_valid_server(self):
        for provider, server in [('cs', True), ('cs', False), ('cs', 1.0), ('cs', '1'),
                                  ('cs', 0), ('cs', -1), ('unknown', 1), (None, 1), (False, 1)]:
            with self.subTest(provider=provider, server=server):
                self.assertIsNone(candidate_config(FixtureStore(), provider, server))

    def test_saved_candidate_must_match_its_storage_key_and_have_a_server(self):
        for replacement in ({'provider': 'dream'}, {'serverId': 2}, {'serverId': True},
                            {'serverId': '1'}, {'serverId': None}):
            wrong = {**config(), **replacement}
            with self.subTest(replacement=replacement):
                store = FixtureStore({'weeklyConfig:cs:1': wrong})
                self.assertIsNone(candidate_config(store, 'cs', 1))
        missing = config()
        missing.pop('serverId')
        self.assertIsNone(candidate_config(FixtureStore({'weeklyConfig:cs:1': missing}), 'cs', 1))
        for saved in (False, 0, [], 'not-a-config'):
            with self.subTest(saved=saved):
                self.assertIsNone(candidate_config(FixtureStore({'weeklyConfig:cs:1': saved}), 'cs', 1))

    def test_saved_candidate_is_preferred_and_returned_as_a_deep_copy(self):
        saved = config()
        saved['source'] = 'explicit saved fixture'
        store = FixtureStore({'weeklyConfig:cs:1': saved})
        before = deepcopy(saved)
        selected = candidate_config(store, 'cs', 1)
        self.assertEqual(selected, before)
        self.assertIsNot(selected, saved)
        selected['tables']['ConstantConf']['recruitTicketId'] = 9999
        selected['sourceEvidence']['kind'] = 'caller mutation'
        self.assertEqual(saved, before)
        self.assertEqual(candidate_config(store, 'cs', 1), before)

    def test_file_and_saved_data_changes_do_not_mutate_an_existing_snapshot(self):
        selected = candidate_config(FixtureStore(), 'cs', 1)
        new = config()
        new['tables']['ConstantConf']['recruitTicketId'] = 9000
        self.write([new])
        self.assertEqual(selected['tables']['ConstantConf']['recruitTicketId'], 1001)
        self.assertEqual(candidate_config(FixtureStore(), 'cs', 1)['tables']['ConstantConf']['recruitTicketId'], 9000)
        saved = config()
        store = FixtureStore({'weeklyConfig:cs:1': saved})
        snapshot = candidate_config(store, 'cs', 1)
        saved['tables']['ConstantConf']['recruitTicketId'] = 8000
        self.assertEqual(snapshot['tables']['ConstantConf']['recruitTicketId'], 1001)

    async def test_absent_or_non_true_current_is_never_promoted_or_executed(self):
        for provider in PROVIDERS:
            for current in ('missing', False, None, 0, 1, 'true'):
                row = config(provider)
                if current == 'missing':
                    row.pop('current')
                else:
                    row['current'] = current
                self.write([row])
                selected = candidate_config(FixtureStore(), provider, 1)
                self.assertIsNotNone(selected)
                wire = AsyncMock()
                wire.request.return_value = {'dataBundleVer': row['version']}
                checked = await verify_runtime_config(selected, provider, 1, wire)
                with self.subTest(provider=provider, current=current):
                    wire.request.assert_not_awaited()
                    self.assertIsNot(checked.get('current'), True)
                    result = recruit_plan(checked, provider)
                    self.assertEqual(result['actions'], [])
                    self.assertIn('config_not_current', {item['reason'] for item in result['blocked']})

    async def test_runtime_version_mismatch_cannot_enable_selected_materials(self):
        for provider in PROVIDERS:
            selected = candidate_config(FixtureStore(), provider, 1)
            wire = AsyncMock()
            wire.request.return_value = {'dataBundleVer': 'different-runtime-version'}
            checked = await verify_runtime_config(selected, provider, 1, wire)
            wire.request.assert_awaited_once_with('system_getdatabundlever', {'isAudit': False})
            self.assertIs(checked['current'], False)
            self.assertIs(selected['current'], True)
            self.assertEqual(recruit_plan(checked, provider)['actions'], [])

    async def test_verified_copy_is_detached_from_candidate_tables(self):
        selected = candidate_config(FixtureStore(), 'cs', 1)
        wire = AsyncMock()
        wire.request.return_value = {'dataBundleVer': selected['version']}
        checked = await verify_runtime_config(selected, 'cs', 1, wire)
        self.assertIs(checked['current'], True)
        self.assertEqual(len(recruit_plan(checked)['actions']), 1)
        checked['tables']['ConstantConf']['recruitTicketId'] = 9999
        self.assertEqual(selected['tables']['ConstantConf']['recruitTicketId'], 1001)

    def test_ambiguous_corrupt_and_oversized_files_do_not_select_any_rule(self):
        payloads = ['not-json', '[]', '{}', '{"configurations":{}}',
                    json.dumps({'configurations': [config(), config()]}),
                    json.dumps({'configurations': [False, None, [], {'provider': 'cs', 'serverId': True}]}),
                    ' ' * (1024 * 1024 + 1)]
        for payload in payloads:
            with self.subTest(payload_size=len(payload)):
                self.path.write_text(payload, encoding='utf8')
                self.assertIsNone(candidate_config(FixtureStore(), 'cs', 1))
        self.path.unlink()
        self.assertIsNone(candidate_config(FixtureStore(), 'cs', 1))


if __name__ == '__main__':
    unittest.main()
