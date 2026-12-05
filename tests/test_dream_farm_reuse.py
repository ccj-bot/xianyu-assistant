import asyncio
import json
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from dream_farm import save_login
from dream_farm_registration import create_batch, advance, tick
from dream_farm_reuse import prepare_reuse, next_slot
from storage import Store, protect


class ReuseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.creds = {'sessionProvider': 'dream', 'url': 'ws://fixture.invalid/agent',
                      'baseUrl': 'http://fixture.invalid', 'roleToken': 'offline', 'serverId': 26501}
        self.source = self.store.save_verified_account('source', '梦想', 'source', self.creds,
                        {'roleId': '11', 'serverId': 26501, 'sessionProvider': 'dream'})
        save_login(self.store, self.source, 'existinguser', 'offlinepass', 26501)
        self.store.set_setting('dreamFarm:' + self.source, {'enabled': False, 'step': 8})
        self.runner = Mock(store=self.store, locks={}, farm_registration_tasks={})
        self.batch = create_batch(self.runner, {'count': 2, 'regionId': 27001,
                              'group': 'new-region', 'requestId': 'a' * 32})
        self.batch['reuseExistingLogins'] = True
        self.store.set_setting('dreamFarmBatch:' + self.batch['id'], self.batch)
        self.store.set_setting('dreamFarmRegistrationCooldown', time.time() + 3600)

    async def asyncTearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def slots(self):
        return json.loads(protect(self.store.db.execute(
            'SELECT secret FROM dream_farm_batch_secrets WHERE id=?',
            (self.batch['id'],)).fetchone()[0], decrypt=True))

    def adapter(self, roles=None, role_server=27001):
        session = Mock()
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)
        adapter = Mock()
        adapter._session.return_value = session
        adapter._begin_login = AsyncMock(return_value={**self.creds, 'serverId': 27001})
        adapter._roles = AsyncMock(return_value={'body': {'roles': roles or {}}})
        adapter._refresh = AsyncMock(side_effect=lambda _, c, bases: c)
        self.runner.hub.dream_login = adapter
        client = Mock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.request = AsyncMock(return_value={'role': {'roleId': 22, 'serverId': role_server, 'name': 'new'}})
        return adapter, client

    async def test_cooldown_does_not_block_new_role_using_existing_login(self):
        adapter, client = self.adapter()
        with patch('dream_farm_registration.DreamClient', return_value=client):
            await advance(self.runner, self.batch['id'])
        value = self.store.setting('dreamFarmBatch:' + self.batch['id'])
        self.assertEqual(value['registered'], 1)
        slot = self.slots()[0]
        self.assertEqual(slot['phase'], 'managed')
        self.assertEqual(slot['username'], 'existinguser')
        self.assertEqual(self.store.account(slot['accountId'])['summary']['serverId'], 27001)
        self.assertEqual(self.store.account(slot['accountId'])['credentials']['expectedRoleId'], 22)
        self.assertEqual(self.store.account(self.source)['summary']['serverId'], 26501)
        adapter._request.assert_not_called()
        self.assertNotIn('offlinepass', json.dumps(value))

    async def test_existing_unassigned_role_is_not_relabelled_as_new(self):
        adapter, client = self.adapter({'27001': {'roleId': 22}})
        with patch('dream_farm_registration.DreamClient', return_value=client):
            await advance(self.runner, self.batch['id'])
        value = self.store.setting('dreamFarmBatch:' + self.batch['id'])
        self.assertEqual(value['state'], 'held')
        self.assertEqual(value['registered'], 0)
        adapter._refresh.assert_not_awaited()

    async def test_same_login_cannot_fill_two_slots_in_same_region(self):
        slots = self.slots()
        self.assertTrue(prepare_reuse(self.store, self.batch, slots))
        self.assertFalse(prepare_reuse(self.store, self.batch, slots))
        self.assertFalse(prepare_reuse(self.store, {**self.batch, 'regionId': 26501}, self.slots()))

    async def test_pending_signup_identity_is_preserved(self):
        slots = self.slots()
        slots[0]['phase'] = 'register_submitted'
        original = dict(slots[0])
        self.assertTrue(prepare_reuse(self.store, self.batch, slots))
        self.assertEqual(slots[0], original)
        self.assertIs(next_slot(slots), slots[1])

    async def test_wrong_region_result_never_enters_batch(self):
        _, client = self.adapter(role_server=26501)
        with patch('dream_farm_registration.DreamClient', return_value=client):
            await advance(self.runner, self.batch['id'])
        self.assertEqual(len(self.store.accounts()), 1)
        self.assertEqual(self.store.setting('dreamFarmBatch:' + self.batch['id'])['registered'], 0)

    async def test_submitted_role_creation_recovers_existing_role(self):
        slots = self.slots()
        prepare_reuse(self.store, self.batch, slots)
        slots[0]['roleCreateSubmitted'] = True
        self.store.execute('UPDATE dream_farm_batch_secrets SET secret=? WHERE id=?',
            (protect(json.dumps(slots).encode()), self.batch['id']))
        adapter, client = self.adapter({'27001': {'roleId': 22}})
        with patch('dream_farm_registration.DreamClient', return_value=client):
            await advance(self.runner, self.batch['id'])
        self.assertEqual(self.store.setting('dreamFarmBatch:' + self.batch['id'])['registered'], 1)
        self.assertEqual(adapter._refresh.call_args.args[1]['expectedRoleId'], 22)

    async def test_tick_runs_reuse_lane_during_signup_cooldown(self):
        with patch('dream_farm_registration.advance', new_callable=AsyncMock) as run:
            tick(self.runner)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            run.assert_awaited_once_with(self.runner, self.batch['id'])

    async def test_main_accounts_without_farm_membership_are_not_candidates(self):
        self.store.execute('DELETE FROM settings WHERE key=?', ('dreamFarm:' + self.source,))
        self.assertFalse(prepare_reuse(self.store, self.batch, self.slots()))

    async def test_already_managed_role_does_not_count_as_additional(self):
        slots = self.slots()
        prepare_reuse(self.store, self.batch, slots)
        slots[0]['roleCreateSubmitted'] = True
        self.store.execute('UPDATE dream_farm_batch_secrets SET secret=? WHERE id=?',
            (protect(json.dumps(slots).encode()), self.batch['id']))
        self.store.save_verified_account('existing target', '梦想', 'existing',
            {**self.creds, 'serverId': 27001}, {'roleId': '22', 'serverId': 27001, 'sessionProvider': 'dream'})
        _, client = self.adapter({'27001': {'roleId': 22}})
        with patch('dream_farm_registration.DreamClient', return_value=client):
            await advance(self.runner, self.batch['id'])
        value = self.store.setting('dreamFarmBatch:' + self.batch['id'])
        self.assertEqual(value['registered'], 0)
        self.assertEqual(value['state'], 'held')
        self.assertEqual(len(self.store.accounts()), 2)
