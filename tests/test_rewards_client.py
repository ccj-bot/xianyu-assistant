"""Check the narrow claim transport before any command reaches a socket."""
import sys
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from game_client import GameClient, GameError
from rewards_client import rewards_client, TaskRewardsClient, DreamTaskRewardsClient
from rewards_config import packaged_card_candidate,verify_runtime_config
from session_hub import SessionHub


class RewardsClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_provider_uses_the_dedicated_claim_transport(self):
        for provider in ('cs', 'wushuang', 'dream'):
            client = rewards_client({'sessionProvider': provider})
            self.assertIsInstance(client, DreamTaskRewardsClient if provider == 'dream' else TaskRewardsClient)
            with patch.object(GameClient, 'request', new=AsyncMock(return_value={})) as wire:
                for command, params in [('system_signinreward', {}),
                                        ('task_checkdailytask', {}),
                                        ('task_claimdailypoint', {'taskId': 101}),
                                        ('task_claimdailyreward', {'rewardId': 9}),
                                        ('task_claimweekreward', {'rewardId': 17}),
                                        ('card_claimreward', {'cardId': 4003}),
                                        ('system_getdatabundlever', {'isAudit': False})]:
                    await client.request(command, params)
                    wire.assert_awaited_with(client, command, params)

    async def test_malformed_or_unlisted_writes_never_reach_transport(self):
        invalid = [('system_signinreward', None), ('system_signinreward', {'count': 1}),
                   ('task_claimdailypoint', {'taskId': True}),
                   ('task_claimdailypoint', {'taskId': '101'}),
                   ('task_claimdailyreward', {'rewardId': 0}),
                   ('task_claimdailyreward', {'rewardId': 9, 'count': 2}),
                   ('task_claimweekreward', {'taskId': 17}),
                   ('card_claimreward', None), ('card_claimreward', {}),
                   ('card_claimreward', {'cardId': True}),
                   ('card_claimreward', {'cardId': '1'}),
                   ('card_claimreward', {'cardId': 0}),
                   ('card_claimreward', {'cardId': 2**53}),
                   ('card_claimreward', {'cardId': 1, 'buy': True}),
                   ('card_buy', {'cardId': 4001}), ('charge_pay', {}),
                   ('system_getdatabundlever', {'isAudit': 0}),
                   ('system_getdatabundlever', {'isAudit': True}),
                   ('system_getdatabundlever', {}),
                   ('task_checkdailytask', {'claim': True}), ('fight_starttower', {}),
                   ('arena_startarea', {}), ('salt_accelerate', {})]
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in ('cs', 'wushuang', 'dream'):
                client = rewards_client({'sessionProvider': provider})
                for command, params in invalid:
                    with self.subTest(provider=provider, command=command, params=params):
                        with self.assertRaises(GameError):
                            await client.request(command, params)
            wire.assert_not_awaited()

    async def test_unknown_provider_rejected_before_constructing_a_connection(self):
        with self.assertRaises(GameError):
            rewards_client({'sessionProvider': 'unverified'})

    async def test_hub_normalizes_the_provider_before_building_claim_transport(self):
        for provider in ('cs', 'wushuang', 'dream'):
            raw = {'sessionProvider': provider, 'url': 'wss://game.example.org/agent',
                   'roleToken': 'OFFLINE-ONLY', 'encoding': 'x' if provider != 'wushuang' else 'lx',
                   'signing': provider == 'dream'}
            if provider == 'dream':raw['clientVersion'] = '202607141130'
            hub = SessionHub()
            client = hub.rewards_client(raw)
            expected = hub._client_credentials(raw)
            self.assertEqual(client.credentials, expected)
            self.assertEqual(client.credentials['encoding'], 'lx' if provider == 'wushuang' else 'x')
            self.assertIs(client.credentials['signing'], provider == 'dream')
            self.assertEqual(client.credentials['roleParams']['platformExt'], 'h5' if provider == 'wushuang' else 'mix')


class RewardConfigTest(unittest.IsolatedAsyncioTestCase):
    def config(self):
        return {'provider': 'cs', 'version': 'fixture-current', 'current': True,
                'source': 'offline actual source', 'serverId': 1, 'tables': {}}

    async def test_matching_version_does_not_mutate_the_stored_candidate(self):
        config = self.config()
        client = AsyncMock()
        client.request.return_value = {'dataBundleVer': 'fixture-current'}
        result = await verify_runtime_config(config, 'cs', 1, client)
        self.assertTrue(result['current'])
        result['tables']['other'] = []
        self.assertEqual(config['tables'], {})
        client.request.assert_awaited_once_with('system_getdatabundlever', {'isAudit': False})

    async def test_other_provider_or_server_never_queries_or_authorizes_tables(self):
        for changes in ({'provider': 'dream'}, {'serverId': 2}, {'serverId': True},
                        {'version': ''}, {'source': ''}):
            config = {**self.config(), **changes}
            client = AsyncMock()
            result = await verify_runtime_config(config, 'cs', 1, client)
            self.assertIs(result['current'], False)
            client.request.assert_not_awaited()

    async def test_missing_or_wrong_version_cannot_authorize_tables(self):
        for response in ({}, None, {'dataBundleVer': 'old'}, {'dataBundleVer': 1}):
            client = AsyncMock()
            client.request.return_value = response
            result = await verify_runtime_config(self.config(), 'cs', 1, client)
            self.assertIs(result['current'], False)

    async def test_connection_loss_stops_instead_of_attempting_a_claim(self):
        client = AsyncMock()
        client.request.side_effect = GameError('disconnected')
        with self.assertRaises(GameError):
            await verify_runtime_config(self.config(), 'cs', 1, client)

    async def test_packaged_candidate_is_scoped_deepcopied_and_requires_runtime_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'cards.json'
            config={**self.config(),'provider':'dream','tables':{'CardConf':[{'id':1,'cardSpend':0}]}}
            path.write_text(json.dumps({'configurations':[config]}),encoding='utf8')
            with patch('rewards_config.CARD_CONFIG_FILE',path):
                for provider,server in [('cs',1),('dream',2),('dream',True),('dream','1')]:
                    self.assertIsNone(packaged_card_candidate(provider,server))
                value=packaged_card_candidate('dream',1)
                self.assertEqual(value,config)
                value['tables'].clear()
                value=packaged_card_candidate('dream',1)
                self.assertTrue(value['tables'])
                client=AsyncMock()
                client.request.return_value={'dataBundleVer':'new-version'}
                self.assertFalse((await verify_runtime_config(value,'dream',1,client))['current'])
                client.request.assert_awaited_once()

    async def test_ambiguous_or_malformed_packaged_candidates_do_not_enable_any_card(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'cards.json'
            for payload in ['invalid','[]',json.dumps({'configurations':[self.config(),self.config()]})]:
                path.write_text(payload,encoding='utf8')
                with patch('rewards_config.CARD_CONFIG_FILE',path):
                    self.assertIsNone(packaged_card_candidate('cs',1))


if __name__ == '__main__':
    unittest.main()
