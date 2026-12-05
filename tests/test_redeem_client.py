"""No-network whitelist tests and real provider frames on an in-memory socket."""
import asyncio
from collections import UserDict
from copy import deepcopy
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dream_session import DreamClient
from game_client import GameClient, GameError
from protocol import decode, wire_decode, wire_encode
from redeem_client import COMMANDS, DreamRedeemClient, RedeemClient, redeem_client
from session_hub import SessionHub


PROVIDERS = ('cs', 'wushuang', 'dream')
TOKEN = 'OFFLINE-REDEMPTION-PACKET-FIXTURE'
ALREADY_REDEEMED = '该礼包码已兑换过'


def credentials(provider='cs'):
    raw = {'sessionProvider': provider, 'url': 'wss://redemption.example.org/agent',
           'roleToken': TOKEN, 'serverId': 1}
    if provider == 'dream':
        raw['clientVersion'] = '202607141130'
    return SessionHub()._client_credentials(raw)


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
        self.client.pending[envelope['seq']].set_result({'code': 0, 'body': {'offlineReply': True}})


class ReaderSocket:
    """Feed real encoded replies through GameClient._reader without a socket."""
    closed = False

    def __init__(self, client, responder):
        self.client = client
        self.responder = responder
        self.frames = []
        self.envelopes = []
        self.incoming = asyncio.Queue()
        self.server_seq = 0

    async def send_bytes(self, raw):
        envelope = wire_decode(raw)
        self.frames.append(raw)
        self.envelopes.append(envelope)
        for response in self.responder(envelope):
            self.server_seq += 1
            value = {'seq': self.server_seq, 'cmd': 'syncrewardresp', **response}
            self.incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.BINARY,
                data=wire_encode(value, self.client.credentials['encoding'])))

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.incoming.get()


class RedeemTransportTest(unittest.IsolatedAsyncioTestCase):
    def attach_reader(self, client, responder):
        socket = ReaderSocket(client, responder)
        client.ws = socket
        reader = asyncio.create_task(client._reader())
        client.tasks = [reader]
        self.addAsyncCleanup(self.stop_reader, reader)
        return socket, reader

    async def stop_reader(self, reader):
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)

    def assert_metadata_cleared(self, client):
        self.assertIsNone(client._redeem_response_seq)
        self.assertIsNone(client._redeem_response_message)

    async def test_provider_factories_have_only_exact_role_and_cdk_whitelist(self):
        self.assertEqual(COMMANDS, {'role_getroleinfo', 'system_claimcdkreward'})
        for provider in PROVIDERS:
            client = redeem_client(credentials(provider))
            self.assertIs(type(client), DreamRedeemClient if provider == 'dream' else RedeemClient)
            self.assertEqual(client.allowed_commands, COMMANDS)
            self.assertEqual(client.redeem_platform_type, 'h5' if provider == 'wushuang' else 'android')
            self.assertIsNone(client.session)
            self.assertIsNone(client.ws)
        for raw in ({}, {'sessionProvider': None}, {'sessionProvider': ''}):
            self.assertIs(type(redeem_client(raw)), RedeemClient)

    async def test_invalid_providers_wrong_client_class_and_mix_platform_are_rejected(self):
        for raw in (None, [], True, {'sessionProvider': []}, {'sessionProvider': {}},
                    {'sessionProvider': True}, {'sessionProvider': 'unknown'}):
            with self.assertRaises(GameError):
                redeem_client(raw)
        with self.assertRaises(GameError):
            RedeemClient(credentials('dream'))
        with self.assertRaises(GameError):
            DreamRedeemClient(credentials('cs'))
        for provider in PROVIDERS:
            with self.assertRaises(GameError):
                redeem_client(credentials(provider), platform_type='mix')

    async def test_real_frames_keep_unicode_and_correct_dream_signing_and_x_lx(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                creds = credentials(provider)
                original = deepcopy(creds)
                client = redeem_client(creds)
                socket = OfflineSocket(client)
                client.ws = socket
                client.tasks = [SimpleNamespace(done=lambda: False)]
                calls = [('role_getroleinfo', client.credentials['roleParams'])]
                calls += [('system_claimcdkreward', {'key': code, 'platformType': client.redeem_platform_type})
                          for code in ('交出太乙，饶你不死！', 'VIP001')]
                for command, body in calls:
                    self.assertEqual(await client.request(command, body), {'offlineReply': True})
                    envelope = socket.envelopes[-1]
                    self.assertEqual(envelope['cmd'], command)
                    self.assertEqual(decode(envelope['body']), body)
                    self.assertTrue(socket.frames[-1].startswith(b'pl' if provider == 'wushuang' else b'px'))
                    if provider == 'dream':
                        digest = hashlib.md5(envelope['body']).hexdigest()
                        text = (TOKEN + '|' + command + '|' + str(envelope['seq']) + '|'
                                + str(envelope['time']) + '|' + digest + '|xianyu-ws-packet-sign-v1')
                        self.assertEqual(envelope['sign'], hashlib.md5(text.encode()).hexdigest())
                    else:
                        self.assertNotIn('sign', envelope)
                self.assertEqual(len(socket.frames), len(calls))
                self.assertEqual(client.pending, {})
                self.assertEqual(creds, original)
                self.assertIsNone(client.session)

    async def test_role_reads_use_exact_normal_fields_and_dream_dispatch(self):
        with patch.object(GameClient, 'request', autospec=True, return_value={}) as wire:
            for provider in PROVIDERS:
                client = redeem_client(credentials(provider))
                expected = client.credentials['roleParams']
                await client.request('role_getroleinfo')
                wire.assert_awaited_with(client, 'role_getroleinfo', expected)
                await client.request('role_getroleinfo', deepcopy(expected))
                wire.assert_awaited_with(client, 'role_getroleinfo', expected)
                wire.reset_mock()
                bad = [False, [], UserDict(expected), {}, {**expected, 'inviteUid': False},
                       {**expected, 'inviteUid': 0.0}, {**expected, 'scene': 0},
                       {**expected, 'clientVersion': 'other'}, {**expected, 'createRole': True},
                       {**expected, 'platformExt': 'h5' if provider != 'wushuang' else 'mix'}]
                for params in bad:
                    with self.assertRaises(GameError):
                        await client.request('role_getroleinfo', params)
                wire.assert_not_awaited()
        client = redeem_client(credentials('dream'))
        with patch.object(DreamClient, 'request', new=AsyncMock(return_value={})) as dispatch:
            await client.request('role_getroleinfo')
            dispatch.assert_awaited_once_with(client, 'role_getroleinfo', client.credentials['roleParams'])

    async def test_bind_card_purchase_and_all_unlisted_commands_never_reach_wire(self):
        commands = ['system_bind2platform', 'system_getdatabundlever', 'card_claimreward',
                    'charge_pay', 'item_openbox', 'salt_accelerate', 'system_signinreward',
                    None, [], {}, True, 1]
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = redeem_client(credentials(provider))
                for command in commands:
                    with self.assertRaises(GameError):
                        await client.request(command, {'key': 'VIP666', 'platformType': client.redeem_platform_type})
            wire.assert_not_awaited()

    async def test_cdk_request_needs_exact_shape_single_raw_code_and_selected_platform(self):
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = redeem_client(credentials(provider))
                valid = {'key': 'VIP666', 'platformType': client.redeem_platform_type}
                invalid = [None, {}, [], UserDict(valid), {**valid, 'count': 1},
                           {'key': 'VIP666'}, {'platformType': client.redeem_platform_type}]
                invalid += [{**valid, 'key': value} for value in ('', ' ', ' VIP666', 'VIP666 ',
                             'VIP666\nVIP001', 'VIP\u200b666', '\tVIP666', 'x' * 129,
                             True, None, [], {})]
                invalid += [{**valid, 'platformType': value} for value in ('mix', 'ios', '', True, None, [], {})]
                for params in invalid:
                    with self.assertRaises(GameError):
                        await client.request('system_claimcdkreward', params)
            wire.assert_not_awaited()

    async def test_explicit_platform_override_is_bound_to_client_and_request(self):
        for provider in PROVIDERS:
            client = redeem_client(credentials(provider), platform_type='ios')
            params = {'key': 'vip666', 'platformType': 'ios'}
            with patch.object(GameClient, 'request', new=AsyncMock(return_value={})) as wire:
                await client.request('system_claimcdkreward', params)
                wire.assert_awaited_once_with(client, 'system_claimcdkreward', params)
                with self.assertRaises(GameError):
                    await client.request('system_claimcdkreward', {**params, 'platformType': 'android'})
                self.assertEqual(wire.await_count, 1)

    async def test_raw_transport_failure_becomes_uncertain_without_second_attempt_or_secret(self):
        for provider in PROVIDERS:
            client = redeem_client(credentials(provider))
            with patch.object(GameClient, 'request', new=AsyncMock(side_effect=OSError('DO-NOT-LEAK-TOKEN'))) as wire:
                with self.assertRaises(GameError) as caught:
                    await client.request('system_claimcdkreward', {'key': 'VIP666',
                                          'platformType': client.redeem_platform_type})
                self.assertEqual(caught.exception.kind, 'uncertain')
                self.assertNotIn('DO-NOT-LEAK', str(caught.exception))
                self.assertEqual(wire.await_count, 1)

    async def test_explicit_game_error_keeps_exact_kind_code_and_is_never_retried(self):
        for provider in PROVIDERS:
            client = redeem_client(credentials(provider))
            for error in (GameError('rejected', 200130), GameError('rejected', 200140),
                          GameError('uncertain'), GameError('network')):
                with patch.object(GameClient, 'request', new=AsyncMock(side_effect=error)) as wire:
                    with self.assertRaises(GameError) as caught:
                        await client.request('system_claimcdkreward', {'key': 'VIP666',
                                              'platformType': client.redeem_platform_type})
                    self.assertIs(caught.exception, error)
                    self.assertEqual(wire.await_count, 1)

    async def test_exact_seq_bound_outer_error_attaches_only_audited_message_with_shared_reply_name(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                client = redeem_client(credentials(provider), platform_type='h5web')
                def reply(request):
                    return [{'resp': request['seq'], 'code': 10000, 'error': ALREADY_REDEEMED,
                             'body': None, 'privateFixture': TOKEN}]
                socket, reader = self.attach_reader(client, reply)
                params = {'key': 'VIP666', 'platformType': 'h5web'}
                with self.assertRaises(GameError) as caught:
                    await client.request('system_claimcdkreward', params)
                error = caught.exception
                self.assertEqual((error.kind, error.code, error.redeem_message),
                                 ('rejected', 10000, ALREADY_REDEEMED))
                self.assertEqual(set(error.__dict__), {'kind', 'code', 'redeem_message'})
                self.assertNotIn(TOKEN, repr(error.__dict__))
                self.assertEqual(len(socket.frames), 1)
                envelope = socket.envelopes[0]
                self.assertEqual((envelope['cmd'], decode(envelope['body'])),
                                 ('system_claimcdkreward', params))
                if provider == 'dream':
                    digest = hashlib.md5(envelope['body']).hexdigest()
                    text = (TOKEN + '|system_claimcdkreward|' + str(envelope['seq']) + '|'
                            + str(envelope['time']) + '|' + digest + '|xianyu-ws-packet-sign-v1')
                    self.assertEqual(envelope['sign'], hashlib.md5(text.encode()).hexdigest())
                else:
                    self.assertNotIn('sign', envelope)
                self.assertFalse(reader.done())
                self.assertEqual(client.pending, {})
                self.assert_metadata_cleared(client)

    async def test_wrong_seq_broadcast_and_boolean_resp_cannot_supply_already_redeemed_message(self):
        for label, make_unrelated in (
            ('other_request', lambda seq: {'resp': seq + 100}),
            ('broadcast', lambda seq: {'resp': 0}),
            ('no_resp', lambda seq: {}),
            ('bool_resp', lambda seq: {'resp': True})):
            with self.subTest(response=label):
                client = redeem_client(credentials())
                def reply(request):
                    unrelated = {'code': 10000, 'error': ALREADY_REDEEMED,
                                 **make_unrelated(request['seq'])}
                    return [unrelated, {'resp': request['seq'], 'code': 10000,
                                        'error': 'PRIVATE-UNCLASSIFIED-' + TOKEN, 'body': None}]
                socket, reader = self.attach_reader(client, reply)
                with self.assertRaises(GameError) as caught:
                    await client.request('system_claimcdkreward', {'key': 'A', 'platformType': 'android'})
                self.assertFalse(hasattr(caught.exception, 'redeem_message'))
                self.assertNotIn(TOKEN, repr(caught.exception.__dict__))
                self.assertEqual(len(socket.frames), 1)
                self.assertFalse(reader.done())
                self.assert_metadata_cleared(client)

    async def test_only_exact_outer_10000_error_text_is_eligible_not_body_or_similar_text(self):
        invalid = [
            {'code': 200130, 'error': ALREADY_REDEEMED},
            {'code': True, 'error': ALREADY_REDEEMED},
            {'code': 10000, 'error': ' ' + ALREADY_REDEEMED},
            {'code': 10000, 'error': ALREADY_REDEEMED + '\n'},
            {'code': 10000, 'error': ALREADY_REDEEMED + TOKEN},
            {'code': 10000, 'error': '该兑换码已兑换过'},
            {'code': 10000, 'error': {'message': ALREADY_REDEEMED, 'secret': TOKEN}},
            {'code': 10000, 'error': [ALREADY_REDEEMED]},
            {'code': 10000, 'message': ALREADY_REDEEMED},
            {'code': 10000, 'body': {'error': ALREADY_REDEEMED}},
        ]
        for response in invalid:
            with self.subTest(response=response):
                client = redeem_client(credentials())
                def reply(request):
                    return [{'resp': request['seq'], **response}]
                socket, reader = self.attach_reader(client, reply)
                with self.assertRaises(GameError) as caught:
                    await client.request('system_claimcdkreward', {'key': 'A', 'platformType': 'android'})
                self.assertEqual(caught.exception.kind, 'rejected')
                self.assertFalse(hasattr(caught.exception, 'redeem_message'))
                self.assertNotIn(TOKEN, repr(caught.exception.__dict__))
                self.assertEqual(len(socket.frames), 1)
                self.assertFalse(reader.done())
                self.assert_metadata_cleared(client)

    async def test_hook_requires_integer_seq_and_code_before_attaching_a_message(self):
        # BON canonicalizes integral floats into integers on the wire. Exercise
        # callback input types directly rather than claiming their wire origin.
        for changes in ({'resp': 1.0}, {'code': 10000.0}, {'resp': True}, {'code': True}):
            with self.subTest(changes=changes):
                client = redeem_client(credentials())
                async def rejected(instance, command, params):
                    instance.on_message('syncrewardresp', None,
                        {'resp': instance.seq + 1, 'code': 10000,
                         'error': ALREADY_REDEEMED, **changes})
                    raise GameError('rejected', 10000)
                with patch.object(GameClient, 'request', new=rejected):
                    with self.assertRaises(GameError) as caught:
                        await client.request('system_claimcdkreward', {'key': 'A', 'platformType': 'android'})
                self.assertFalse(hasattr(caught.exception, 'redeem_message'))
                self.assert_metadata_cleared(client)

    async def test_late_previous_cdk_reply_and_role_read_cannot_reuse_last_request_metadata(self):
        client = redeem_client(credentials())
        def reply(request):
            response = {'resp': request['seq'], 'code': 10000, 'error': ALREADY_REDEEMED}
            if request['seq'] == 1 or request['cmd'] == 'role_getroleinfo':
                return [response]
            return [{'resp': 1, 'code': 10000, 'error': ALREADY_REDEEMED},
                    {'resp': request['seq'], 'code': 10000, 'error': 'unclassified'}]
        socket, _ = self.attach_reader(client, reply)
        params = {'key': 'A', 'platformType': 'android'}
        with self.assertRaises(GameError) as first:
            await client.request('system_claimcdkreward', params)
        self.assertEqual(first.exception.redeem_message, ALREADY_REDEEMED)
        with self.assertRaises(GameError) as role_error:
            await client.request('role_getroleinfo')
        self.assertFalse(hasattr(role_error.exception, 'redeem_message'))
        with self.assertRaises(GameError) as later:
            await client.request('system_claimcdkreward', params)
        self.assertFalse(hasattr(later.exception, 'redeem_message'))
        self.assertEqual([envelope['cmd'] for envelope in socket.envelopes],
                         ['system_claimcdkreward', 'role_getroleinfo', 'system_claimcdkreward'])
        self.assert_metadata_cleared(client)

    async def test_reused_game_error_object_is_scrubbed_for_next_cdk_and_role_request(self):
        client = redeem_client(credentials())
        error = GameError('rejected', 10000)
        async def rejected(instance, command, params):
            if params.get('key') == 'A':
                instance.on_message('syncrewardresp', None,
                    {'resp': instance.seq + 1, 'code': 10000, 'error': ALREADY_REDEEMED})
            raise error
        with patch.object(GameClient, 'request', new=rejected):
            with self.assertRaises(GameError) as first:
                await client.request('system_claimcdkreward', {'key': 'A', 'platformType': 'android'})
            self.assertEqual(first.exception.redeem_message, ALREADY_REDEEMED)
            with self.assertRaises(GameError) as second:
                await client.request('system_claimcdkreward', {'key': 'B', 'platformType': 'android'})
            self.assertIs(second.exception, error)
            self.assertFalse(hasattr(second.exception, 'redeem_message'))
            error.redeem_message = ALREADY_REDEEMED
            with self.assertRaises(GameError) as role_error:
                await client.request('role_getroleinfo')
            self.assertFalse(hasattr(role_error.exception, 'redeem_message'))
        self.assert_metadata_cleared(client)

    async def test_bad_envelope_hook_is_inert_and_does_not_expose_parser_exception(self):
        class BrokenEnvelope(UserDict):
            def get(self, *args, **kwargs):
                raise ValueError('PRIVATE-ENVELOPE-' + TOKEN)
        client = redeem_client(credentials())
        async def rejected(instance, command, params):
            for envelope in (None, [], TOKEN, BrokenEnvelope(), {'resp': None}):
                instance.on_message('syncrewardresp', None, envelope)
            raise GameError('rejected', 10000)
        with patch.object(GameClient, 'request', new=rejected):
            with self.assertRaises(GameError) as caught:
                await client.request('system_claimcdkreward', {'key': 'A', 'platformType': 'android'})
            self.assertFalse(hasattr(caught.exception, 'redeem_message'))
            self.assertNotIn(TOKEN, repr(caught.exception.__dict__))
        self.assert_metadata_cleared(client)

    async def test_captured_text_cannot_change_transport_failure_into_already_redeemed(self):
        client = redeem_client(credentials())
        for failure in (GameError('network'), GameError('uncertain'), OSError('PRIVATE-' + TOKEN)):
            async def fail(instance, command, params):
                instance.on_message('syncrewardresp', None,
                    {'resp': instance.seq + 1, 'code': 10000, 'error': ALREADY_REDEEMED})
                raise failure
            with self.subTest(failure=type(failure).__name__):
                with patch.object(GameClient, 'request', new=fail):
                    with self.assertRaises(GameError) as caught:
                        await client.request('system_claimcdkreward', {'key': 'A', 'platformType': 'android'})
                self.assertFalse(hasattr(caught.exception, 'redeem_message'))
                self.assertNotIn(TOKEN, repr(caught.exception.__dict__))
                self.assert_metadata_cleared(client)

    async def test_success_ack_body_is_unchanged_and_cannot_seed_a_later_error_label(self):
        client = redeem_client(credentials('dream'), platform_type='h5web')
        body = {'code': 0, 'status': 'done', 'msg': '该兑换码已领取，奖励已到账', 'reward': []}
        def reply(request):
            if request['seq'] == 1:
                return [{'resp': request['seq'], 'code': 0, 'error': ALREADY_REDEEMED, 'body': body}]
            return [{'resp': request['seq'], 'code': 10000, 'body': None}]
        socket, _ = self.attach_reader(client, reply)
        params = {'key': 'VIP999', 'platformType': 'h5web'}
        self.assertEqual(await client.request('system_claimcdkreward', params), body)
        self.assert_metadata_cleared(client)
        with self.assertRaises(GameError) as caught:
            await client.request('system_claimcdkreward', {**params, 'key': 'another-code'})
        self.assertFalse(hasattr(caught.exception, 'redeem_message'))
        self.assertEqual(len(socket.frames), 2)
        self.assert_metadata_cleared(client)

    async def test_cancellation_is_not_swallowed_or_replayed(self):
        client = redeem_client(credentials())
        async def cancel(instance, command, params):
            client.on_message('syncrewardresp', None,
                {'resp': client.seq + 1, 'code': 10000, 'error': ALREADY_REDEEMED})
            raise asyncio.CancelledError()
        with patch.object(GameClient, 'request', new=AsyncMock(side_effect=cancel)) as wire:
            with self.assertRaises(asyncio.CancelledError):
                await client.request('system_claimcdkreward', {'key': 'VIP666', 'platformType': 'android'})
            self.assertEqual(wire.await_count, 1)
        self.assert_metadata_cleared(client)
        client.on_message('syncrewardresp', None, {'resp': 1, 'code': 10000, 'error': ALREADY_REDEEMED})
        self.assert_metadata_cleared(client)


if __name__ == '__main__':
    unittest.main()
