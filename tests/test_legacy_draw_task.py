"""Offline native state transitions using the real Runner and SQLite store."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client import GameClient, GameError
from cultivation_client import legacy_draw_client, cultivation_client
from jobs import Runner
from legacy_draw_config import packaged_legacy_config
from legacy_draw_state import exchange_privilege
from legacy_draw_task import legacy_draw_options, run_legacy_draw
from storage import Store


NOW = 1792900000000
CREDENTIALS = {'sessionProvider': 'dream', 'serverId': 1}
SUMMARY = {'roleId': '42', 'serverId': 1}
WRITES = {'legacy_create', 'legacy_resolve', 'legacy_exchangeexp',
          'legacy_upgradecreatelevel', 'legacy_speedcreatelevel'}


class Hub:
    @staticmethod
    def provider(credentials):
        return credentials['sessionProvider']

    @staticmethod
    def client(_):
        raise AssertionError('network client must not be constructed')

    async def refresh(self, credentials):
        return credentials


def instance(uid, legacy_id=1):
    return {'uId': uid, 'legacyId': legacy_id, 'scheduleId': 11,
            'isLocked': False, 'max': False, 'fS': False}


class NativeState:
    """Server model mutates actual balances before producing native receipts."""
    server_time_ms = NOW

    def __init__(self, store, *, level=10, exp=0, fail=None, account_id='a'):
        self.store, self.calls, self.fail = store, [], fail
        self.account_id = account_id
        self.config = packaged_legacy_config()['config']
        self.legacy = {'scheduleId': 11, 'createLevelId': level, 'exp': exp,
            'createLevelEndTime': 0, 'usedUId': '', 'legacyStorage': {}}
        self.role = {'roleId': 42, 'serverId': 1, 'lord': {'level': 6000},
            'levelId': 8001, 'diamond': 100000,
            'items': {'37007': {'itemId': 37007, 'quantity': 10000000}},
            'statistics': {}, 'statisticsTime': {}}
        self.serial = 0

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command == 'system_getdatabundlever':
            return {'dataBundleVer': '22703' if self.fail != 'version' else 'old'}
        if command == 'role_getroleinfo':
            return {'role': deepcopy(self.role)}
        if command == 'legacy_getinfo':
            return {'roleLegacy': deepcopy(self.legacy)}
        assert command in WRITES, command
        assert self.store.setting('cultivationAttempt:' + self.account_id)['status'] == 'in_flight'
        assert self.store.setting('legacyDrawLedger:' + self.account_id)['status'] == 'intent'
        if self.fail == 'reject':
            raise GameError('rejected')
        if self.fail == 'network':
            raise GameError('uncertain')
        if self.fail == 'cancel':
            raise asyncio.CancelledError()
        response = {}
        if command == 'legacy_create':
            self.role['items']['37007']['quantity'] -= params['num'] * 200
            uids = []
            for _ in range(params['num']):
                self.serial += 1
                uid = 'new-' + str(self.serial)
                self.legacy['legacyStorage'][uid] = instance(uid, 601 if self.fail == 'rare' else 1)
                uids.append(uid)
            self.legacy['exp'] += params['num'] * 100
            response['uIds'] = uids
        elif command == 'legacy_upgradecreatelevel':
            level = self.legacy['createLevelId']
            conf = self.config['LegacyCreateLevelConf'][str(level)]
            self.legacy['exp'] -= conf['levelUpConsume']
            self.legacy['createLevelEndTime'] = self.server_time_ms + conf['levelUpCoolDown'] * 1000
        elif command == 'legacy_speedcreatelevel':
            self.role['diamond'] -= params['diamond']
            self.legacy['createLevelId'] += 1
            self.legacy['createLevelEndTime'] = 0
        elif command == 'legacy_exchangeexp':
            self.role['items']['37007']['quantity'] -= params['itemCnt']
            self.legacy['exp'] += params['itemCnt'] // 10 * 8
        elif command == 'legacy_resolve':
            for uid in params['uIds']:
                del self.legacy['legacyStorage'][uid]
                self.legacy['exp'] += 50
            response['reward'] = []
        if self.fail == 'balance':
            self.role['diamond'] -= 1
        response['roleLegacy'] = deepcopy(self.legacy)
        if self.fail == 'uid':
            response['uIds'] = ['foreign']
        return response


class DrawRunnerTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_balance_receipts_avoid_per_draw_full_role_reads(self):
        class PatchedState(NativeState):
            async def request(self,command,params):
                result=await super().request(command,params)
                if command in ('legacy_create','legacy_resolve'):
                    result['role']={'items':{'37007':deepcopy(self.role['items']['37007'])}}
                return result
        client=PatchedState(self.store)
        result=await self.execute(client,{'drawCount':150,'keepOnlyRare':True,'stopOnRare':False})
        self.assertEqual(result['draws'],150)
        self.assertEqual(result['state'],'done')
        self.assertLess(sum(c=='role_getroleinfo' for c,p in client.calls),12)
        self.assertEqual(client.legacy['legacyStorage'],{})

    async def test_malformed_balance_receipt_stops_before_another_draw(self):
        class BadPatch(NativeState):
            async def request(self,command,params):
                result=await super().request(command,params)
                if command=='legacy_create':
                    result['role']={'items':{'37007':{'quantity':self.role['items']['37007']['quantity']+1}}}
                return result
        client=BadPatch(self.store)
        result=await self.execute(client,{'drawCount':100,'keepOnlyRare':True,'stopOnRare':False})
        self.assertEqual(result['state'],'uncertain')
        self.assertEqual(sum(c=='legacy_create' for c,p in self.writes(client)),1)

    async def test_live_rare607_is_named_and_retained_while_continuing(self):
        client=NativeState(self.store)
        client.legacy['legacyStorage']={'rare607':instance('rare607',607)}
        result=await self.execute(client,{'drawCount':10,'keepOnlyRare':True,'stopOnRare':False})
        self.assertEqual(result['draws'],10)
        self.assertEqual(result['keptRareNames'],['珍·大力金刚腿'])
        self.assertEqual(set(client.legacy['legacyStorage']),{'rare607'})
    async def test_continue_with_existing_rare_batches_cleanup_and_fresh_checks(self):
        client=NativeState(self.store)
        client.legacy['legacyStorage']={'rare':instance('rare',608)}
        result=await self.execute(client,{'drawCount':100,'keepOnlyRare':True,'stopOnRare':False})
        writes=self.writes(client)
        self.assertEqual(result['draws'],100)
        self.assertEqual(result['keptRareCount'],1)
        self.assertEqual(set(client.legacy['legacyStorage']),{'rare'})
        self.assertEqual([len(p['uIds']) for c,p in writes if c=='legacy_resolve'],[50,50])
        # One role read per snapshot plus the initial eligibility read.
        self.assertEqual(sum(c=='role_getroleinfo' for c,p in client.calls),len(writes)+2)

    async def test_exhausted_materials_flush_partial_cleanup_batch(self):
        client=NativeState(self.store)
        client.legacy['legacyStorage']={'rare':instance('rare',608)}
        client.role['items']['37007']['quantity']=6200
        result=await self.execute(client,{'drawCount':100000,'keepOnlyRare':True,'stopOnRare':False})
        self.assertEqual(result['stopReason'],'insufficient_dust')
        self.assertEqual(result['draws'],31)
        self.assertEqual(set(client.legacy['legacyStorage']),{'rare'})

    async def test_live_rare_608_is_kept_and_nonrare_cleaned_without_more_draws(self):
        client = NativeState(self.store)
        client.legacy['legacyStorage'] = {
            'rare608': instance('rare608', 608), 'ordinary': instance('ordinary', 401)}
        result = await self.execute(client, {'keepOnlyRare': True})
        self.assertEqual(result['state'], 'done')
        self.assertEqual(result['bestQuality'], 7)
        self.assertEqual(set(client.legacy['legacyStorage']), {'rare608'})
        self.assertFalse(any(c == 'legacy_create' for c, _ in self.writes(client)))

    async def test_rare_only_restart_keeps_existing_rare_and_cleans_without_drawing(self):
        client=NativeState(self.store)
        client.legacy['legacyStorage']={'old-rare':instance('old-rare',606),'old-gold':instance('old-gold',501)}
        await self.execute(client,{'keepOnlyRare':True})
        self.assertEqual(set(client.legacy['legacyStorage']),{'old-rare'})
        self.assertFalse(any(c=='legacy_create' for c,p in self.writes(client)))

    async def test_rare_only_resolves_existing_nonrare_and_final_batch(self):
        client=NativeState(self.store)
        client.legacy['legacyStorage']={'old-gold':instance('old-gold',501),'old-rare':instance('old-rare',601)}
        result=await self.execute(client,{'drawCount':11,'keepOnlyRare':True,'stopOnRare':False})
        self.assertEqual(set(client.legacy['legacyStorage']),{'old-rare'})
        self.assertEqual(sum(p['num'] for c,p in self.writes(client) if c=='legacy_create'),11)
        self.assertTrue(any('old-gold' in p['uIds'] for c,p in self.writes(client) if c=='legacy_resolve'))

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.runner = Runner(self.store, session_hub=Hub(), client_factory=Hub.client)

    async def asyncTearDown(self):
        await self.runner.close()
        self.store.db.close()
        self.temp.cleanup()

    async def execute(self, client, options=None, credentials=None):
        job = uuid.uuid4().hex
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES(?,'legacy_draw','running','offline')", (job,))
        self.store.execute("INSERT INTO items(job_id,account_id,state) VALUES(?,'a','running')", (job,))
        return await run_legacy_draw(self.runner, job, 'a', client,
            credentials or CREDENTIALS, {}, SUMMARY,
            {'drawCount': 11, **(options or {})})

    def writes(self, client):
        return [entry for entry in client.calls if entry[0] in WRITES]

    async def test_actual_ten_draw_native_batches_and_durable_receipts(self):
        client = NativeState(self.store)
        result = await self.execute(client)
        self.assertEqual(result['state'], 'done')
        self.assertEqual(self.writes(client), [('legacy_create', {'num': 10}), ('legacy_create', {'num': 1})])
        self.assertEqual(result['draws'], 11)
        self.assertEqual(self.store.setting('cultivationAttempt:a')['status'], 'confirmed')
        self.assertEqual(self.store.setting('legacyDrawLedger:a')['progress']['target_draws'], 11)

    async def test_preparation_upgrade_speedup_then_actual_ten(self):
        client = NativeState(self.store, level=9, exp=999900)
        result = await self.execute(client, {'drawCount': 1})
        self.assertEqual(result['state'], 'done')
        self.assertEqual([name for name, _ in self.writes(client)], [
            'legacy_create', 'legacy_upgradecreatelevel', 'legacy_speedcreatelevel', 'legacy_create'])
        self.assertEqual(result['preparationDraws'], 1)
        self.assertEqual(result['furnaceLevel'], 10)
        self.assertEqual(result['diamondSpeedupSpent'], 43200)

    async def test_wait_has_no_sleep_and_restart_continues_existing_upgrade(self):
        client = NativeState(self.store, level=9, exp=1000000)
        result = await self.execute(client, {'maxDiamondSpeedup': 0})
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual([name for name, _ in self.writes(client)], ['legacy_upgradecreatelevel'])
        result = await self.execute(client, {'drawCount': 1})
        self.assertEqual(result['state'], 'done')
        self.assertEqual([name for name, _ in self.writes(client)].count('legacy_upgradecreatelevel'), 1)

    async def test_expired_unsettled_upgrade_never_reissued(self):
        client = NativeState(self.store, level=9, exp=1000000)
        client.legacy['createLevelEndTime'] = NOW - 1000
        result = await self.execute(client)
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual(self.writes(client), [])

    async def test_unknown_transport_receipt_and_cancel_hold_across_sqlite_restart(self):
        for failure in ('network', 'balance', 'uid', 'cancel'):
            with self.subTest(failure=failure):
                self.store.set_setting('cultivationAttempt:a', None)
                client = NativeState(self.store, fail=failure)
                if failure == 'cancel':
                    with self.assertRaises(asyncio.CancelledError):
                        await self.execute(client)
                else:
                    result = await self.execute(client)
                    self.assertEqual(result['state'], 'uncertain')
                self.assertIn(self.store.setting('cultivationAttempt:a')['status'], ('uncertain', 'interrupted'))
                await self.runner.close()
                self.store.db.close()
                self.store = Store(self.temp.name)
                self.runner = Runner(self.store, session_hub=Hub(), client_factory=Hub.client)
                client.store = self.store
                result = await self.execute(client)
                self.assertEqual(result['state'], 'uncertain')
                self.assertEqual(len(self.writes(client)), 1)

    async def test_rejection_is_known_and_no_automatic_retry(self):
        client = NativeState(self.store, fail='reject')
        result = await self.execute(client)
        self.assertEqual(result['state'], 'rejected')
        self.assertEqual(len(self.writes(client)), 1)
        self.assertEqual(self.store.setting('cultivationAttempt:a')['status'], 'rejected')

    async def test_gate_config_season_identity_and_explicit_prepare_option(self):
        for failure in ('level', 'lord', 'version', 'season', 'identity', 'prepare'):
            with self.subTest(failure=failure):
                client = NativeState(self.store, level=9)
                options = {}
                if failure == 'level': client.role['levelId'] = 8000
                if failure == 'lord': client.role['lord']['level'] = 5999
                if failure == 'version': client.fail = failure
                if failure == 'season': client.legacy['scheduleId'] = 10
                if failure == 'identity': client.role['roleId'] = 43
                if failure == 'prepare': options['autoPrepareFurnace'] = False
                result = await self.execute(client, options)
                self.assertNotEqual(result['state'], 'done')
                self.assertEqual(self.writes(client), [])

    async def test_only_current_verified_privilege_allows_exp_exchange(self):
        client = NativeState(self.store, level=9, exp=999992)
        client.role['statistics'] = {'legacy:charge': 8800}
        client.role['statisticsTime'] = {'legacy:charge': NOW // 1000}
        result = await self.execute(client, {'drawCount': 1, 'allowExchangeExp': True, 'maxExchangeDust': 10})
        self.assertEqual(result['state'], 'done')
        self.assertEqual(self.writes(client)[0], ('legacy_exchangeexp', {'itemCnt': 10}))

    async def test_rare_stops_after_native_batch(self):
        client = NativeState(self.store, fail='rare')
        result = await self.execute(client)
        self.assertEqual(result['state'], 'done')
        self.assertEqual(result['draws'], 10)
        self.assertEqual(result['bestQuality'], 7)

    async def test_preparation_reserves_final_draw_materials_and_enforces_budget(self):
        for budget, dust, expected in ((0, 10000, 'preparation_draw_budget_exhausted'),
                                       (20000, 200, 'preparation_material_reserve')):
            client = NativeState(self.store, level=9, exp=999900)
            client.role['items']['37007']['quantity'] = dust
            result = await self.execute(client, {'drawCount': 1, 'maxPreparationDraws': budget})
            self.assertEqual(result['stopReason'], expected)
            self.assertEqual(self.writes(client), [])

    async def test_shared_hangup_in_flight_barrier_prevents_draw_dispatch(self):
        self.store.set_setting('cultivationAttempt:a', {'command': 'legacy_claimhangup', 'status': 'in_flight'})
        client = NativeState(self.store)
        result = await self.execute(client)
        self.assertEqual(result['state'], 'uncertain')
        self.assertEqual(client.calls, [])

    async def test_full_baseline_inventory_is_preserved(self):
        client = NativeState(self.store)
        client.legacy['legacyStorage'] = {str(i): instance(str(i)) for i in range(2000)}
        result = await self.execute(client)
        self.assertEqual(result['stopReason'], 'bag_full_no_safe_cleanup')
        self.assertEqual(self.writes(client), [])

    async def test_cleanup_never_uses_baseline_even_when_bag_fills(self):
        client = NativeState(self.store, level=9, exp=999000)
        client.legacy['legacyStorage'] = {str(i): instance(str(i)) for i in range(490)}
        # Require 11 preparations so the first ten fill the bag and only these
        # ten may be resolved. Existing 490 items survive unchanged.
        client.legacy['exp'] = 998900
        result = await self.execute(client, {'drawCount': 1})
        self.assertEqual(result['state'], 'done')
        resolved = [params['uIds'] for name, params in self.writes(client) if name == 'legacy_resolve']
        self.assertEqual(len(resolved), 1)
        self.assertTrue(all(uid.startswith('new-') for uid in resolved[0]))
        self.assertTrue(set(str(i) for i in range(490)) <= set(client.legacy['legacyStorage']))

    def test_options_reject_bool_numbers_unknown_and_unbounded_inputs(self):
        for options in ({'drawCount': True}, {'drawCount': 0}, {'maxDiamondSpeedup': -1},
                        {'unknown': True}, {'allowExchangeExp': 1}):
            with self.assertRaises(ValueError): legacy_draw_options(options)

    def test_stale_or_unknown_charge_does_not_grant_privilege(self):
        config = packaged_legacy_config()['config']
        season = config['LegacyScheduleConf']['11']
        for role, expected in (({}, None),
                ({'statistics': {'legacy:charge': 8800}, 'statisticsTime': {'legacy:charge': 1}}, False),
                ({'statistics': {'legacy:charge': 8700}, 'statisticsTime': {'legacy:charge': NOW//1000}}, False)):
            self.assertIs(exchange_privilege(config, season, role), expected)


class DrawTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_strict_native_command_parameters_and_old_factory_compatibility(self):
        client = legacy_draw_client(CREDENTIALS)
        with patch.object(GameClient, 'request', new_callable=AsyncMock) as transport:
            for command, params in (
                    ('legacy_create', {'num': 10}), ('legacy_upgradecreatelevel', {}),
                    ('legacy_speedcreatelevel', {'diamond': 10}),
                    ('legacy_exchangeexp', {'itemCnt': 20}), ('legacy_resolve', {'uIds': ['a']})):
                await client.request(command, params)
            self.assertEqual(transport.await_count, 5)
            for command, params in (
                    ('legacy_create', {'num': True}), ('legacy_create', {'num': 100}),
                    ('legacy_speedcreatelevel', {'diamond': 0}),
                    ('legacy_exchangeexp', {'itemCnt': 11}),
                    ('legacy_resolve', {'uIds': ['a', 'a']}), ('item_use', {})):
                with self.assertRaises(GameError): await client.request(command, params)
            self.assertEqual(transport.await_count, 5)
            with self.assertRaises(GameError):
                await cultivation_client(CREDENTIALS).request('legacy_upgradecreatelevel', {})
        for provider in ('cs', 'wushuang', 'dianfeng'):
            with self.assertRaises(GameError):
                legacy_draw_client({'sessionProvider': provider})


if __name__ == '__main__':
    unittest.main()
