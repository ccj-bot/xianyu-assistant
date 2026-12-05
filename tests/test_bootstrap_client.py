"""Growth transport boundaries; the underlying request is always a fixture."""
import unittest
from unittest.mock import AsyncMock, patch

from bootstrap_client import DreamBootstrapClient, bootstrap_client, validate_growth_command
from bootstrap_config import verified_bootstrap_config
from dream_session import role_params
from game_client import GameClient, GameError


class GrowthClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.credentials = {'sessionProvider': 'dream', 'expectedRoleId': '42', 'serverId': 1}
        self.client = DreamBootstrapClient(self.credentials)

    async def test_combat_purchase_and_arbitrary_growth_bodies_never_reach_transport(self):
        bad = [('fight_startlevel', {}), ('fight_level', {}), ('legacy_create', {}),
               ('hero_lordupgradelevel', {'upgradeNum': True}),
               ('hero_heroupgradelevel', {'heroId': 106, 'upgradeNum': 50}),
               ('hero_gointobattle', {'heroId': 111, 'slot': 1}),
               ('item_openpack', {'itemId': 5096, 'number': 1, 'index': 0}),
               ('item_openpack', {'itemId': 3201, 'number': 10, 'index': 999})]
        with patch.object(GameClient, 'request', new_callable=AsyncMock) as send:
            for command, params in bad:
                with self.subTest(command=command, params=params), self.assertRaises(GameError):
                    await self.client.request(command, params)
        send.assert_not_awaited()

    async def test_role_query_keeps_native_identity_validation(self):
        with patch.object(GameClient, 'request', new=AsyncMock(return_value={
            'role': {'roleId': 99, 'serverId': 1}})):
            with self.assertRaises(GameError):
                await self.client.request('role_getroleinfo', role_params(self.credentials))

    async def test_expected_native_growth_body_is_passed_without_rewriting(self):
        params = {'heroId': 111, 'upgradeNum': 50}
        with patch.object(GameClient, 'request', new=AsyncMock(return_value={'role': {}})) as send:
            await self.client.request('hero_heroupgradelevel', params)
        send.assert_awaited_once_with(self.client, 'hero_heroupgradelevel', params)

    async def test_changed_configuration_blocks_the_growth_plan(self):
        fake = AsyncMock()
        fake.credentials = dict(self.credentials)
        fake.request.return_value = {'dataBundleVer': 'NEW-VERSION'}
        with self.assertRaises(GameError):
            await verified_bootstrap_config(fake)
        fake.request.assert_awaited_once_with('system_getdatabundlever', {'isAudit': False})

    async def test_provider_cannot_be_substituted(self):
        for provider in ('cs', 'wushuang', 'dianfeng'):
            with self.subTest(provider=provider), self.assertRaises(GameError):
                bootstrap_client({**self.credentials, 'sessionProvider': provider})
        with self.assertRaises(GameError):
            validate_growth_command('system_getdatabundlever', {'isAudit': 0})
