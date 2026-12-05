"""Offline inventory, bounded-use, restart, and control-boundary checks."""
import asyncio
from collections import UserDict
from copy import deepcopy
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from game_client import GameError
import item_use
from item_use import (ITEMS, MAX_COUNT, item_use_options, item_use_view,
                      mark_items_interrupted, run_items, verify_item_use)
from storage import Store
from task_control import WorkflowStopRequested


NOW = 1792806123000
ACCOUNT = 'offline-material-account'
ROLE_ID = '9001'
SERVER_ID = 1


def credentials(provider='cs'):
    return {'sessionProvider': provider, 'serverId': SERVER_ID,
            'url': 'wss://items.example.invalid/agent', 'roleToken': 'OFFLINE-ONLY'}


def role(quantity=100):
    return {'role': {'roleId': int(ROLE_ID), 'serverId': SERVER_ID,
                     'items': {str(item_id): {'itemId': item_id, 'quantity': quantity}
                               for item_id, _ in ITEMS}, 'expireItems': {}}}


def inventory(body, item_id=1001, now=NOW):
    return next(row for row in item_use_view(body, provider='cs', server_time_ms=now,
                expected_role_id=ROLE_ID, expected_server_id=SERVER_ID)['items']
                if row['itemId'] == item_id)


def recruit(number=1):
    return {'itemId': 1001, 'number': number, 'command': 'hero_recruit',
            'params': {'recruitNumber': number, 'recruitType': 1, 'byClub': False}}


def receipt(command, number):
    # Frozen native field layout: the client displays protocol reward[], then
    # wraps it in a UI model called result. The legacy wire result may be empty.
    return ({'reward': [{'type': 2, 'itemId': 301, 'value': 1} for _ in range(number)],
             'result': [], 'cDTime': 0}
            if command == 'hero_recruit'
            else {'reward': [{'type': 2, 'itemId': 1001, 'value': number}], 'openCDTime': 0})


class FakeStore:
    def __init__(self):
        self.values = {}
        self.marks = []
        self.logs = []

    def setting(self, key, default=None):
        return deepcopy(self.values.get(key, default))

    def set_setting(self, key, value):
        self.values[key] = deepcopy(value)

    def mark_account(self, *args):
        self.marks.append(args)

    def log(self, *args):
        self.logs.append(args)


class FakeRunner:
    def __init__(self, store=None):
        self.store = store or FakeStore()
        self.control_versions = {}
        self.hub = SimpleNamespace(provider=lambda value: value.get('sessionProvider') or 'cs')
        self.stopped = False
        self.items = []
        self.on_checkpoint = None
        self.checkpoints = 0

    async def checkpoint(self, job_id, account_id):
        self.checkpoints += 1
        if self.on_checkpoint:
            await self.on_checkpoint(self.checkpoints)
        if self.stopped:
            raise WorkflowStopRequested()

    async def workflow_checkpoint(self, job_id, account_id):
        await self.checkpoint(job_id, account_id)

    def item(self, *args):
        self.items.append(args)


class FakeClient:
    server_time_ms = NOW

    def __init__(self, runner, body=None):
        self.runner = runner
        self.body = deepcopy(body if body is not None else role())
        self.calls = []
        self.reads = 0
        self.read_handler = None
        self.write_handler = None
        self.refund = 0

    def writes(self):
        return [(command, params) for command, params in self.calls if command != 'role_getroleinfo']

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command == 'role_getroleinfo':
            self.reads += 1
            value = deepcopy(self.body)
            if self.read_handler:
                await self.read_handler(self.reads)
            return value
        history = self.runner.store.setting('itemUseHistory:' + ACCOUNT)
        assert history['entries'][-1]['status'] == 'in_flight', 'intent must commit before network dispatch'
        if self.write_handler:
            return await self.write_handler(command, params)
        item_id = 1001 if command == 'hero_recruit' else params['itemId']
        number = params['recruitNumber'] if command == 'hero_recruit' else params['number']
        self.body['role']['items'][str(item_id)]['quantity'] += self.refund * number - number
        return receipt(command, number)


async def run(runner, client, quantities=None, *, execute=True, job_id='job-1', provider='cs', **kwargs):
    options = {} if not execute else {'quantities': quantities or {}, **kwargs}
    await run_items(runner, job_id, ACCOUNT, client, credentials(provider), {},
                    {'roleId': ROLE_ID, 'serverId': SERVER_ID, 'sessionProvider': provider},
                    execute=execute, options=options)


class ItemUseOptionsTest(unittest.TestCase):
    def test_large_counts_stay_exact_and_zero_unsupported_is_allowed(self):
        self.assertEqual(item_use_options({'quantities': {'1001': 2**200, '2001': '00023', '6001': '0'}}),
                         {'quantities': {'1001': str(2**200), '2001': '23', '6001': '0'}, 'maxActions': 100})

    def test_unsafe_coercions_and_out_of_range_quantities_are_rejected(self):
        values = (True, False, None, -1, 1.0, '', '-0', '-1', '+1', ' 1', '1 ', '1.0',
                  '1e3', '１２', '١', '0\n', [], {}, MAX_COUNT + 1, str(MAX_COUNT + 1), '9'*10000)
        for value in values:
            with self.subTest(value=type(value).__name__):
                with self.assertRaises(ValueError):
                    item_use_options({'quantities': {'1001': value}})

    def test_options_only_accept_known_exact_fields(self):
        invalid = (None, [], False, UserDict(), {'buy': True}, {'quantities': []},
                   {'quantities': {'01001': 1}}, {'quantities': {1001: 1}},
                   {'quantities': {'9000': 1}}, {'quantities': {'2005': 1}},
                   {'quantities': {'1011': 1}})
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    item_use_options(value)
        for value in (True, False, None, 0, -1, 5001, 1.0, '100'):
            with self.assertRaises(ValueError):
                item_use_options({'maxActions': value})

    def test_read_options_must_be_empty(self):
        self.assertEqual(item_use_options({}, execute=False), {})
        for value in ({'quantities': {}}, {'maxActions': 1}, [], None):
            with self.assertRaises(ValueError):
                item_use_options(value, execute=False)


class ItemInventoryTest(unittest.TestCase):
    def test_inventory_quantities_all_decimal_strings_and_support_is_explicit(self):
        view = item_use_view(role(2**200), server_time_ms=NOW)
        self.assertEqual(len(view['items']), 16)
        self.assertEqual(sum(row['supported'] for row in view['items']), 5)
        for row in view['items']:
            self.assertEqual(row['quantity'], str(2**200))
            self.assertEqual(row['regularQuantity'], str(2**200))
            self.assertEqual(row['knownExpiringQuantity'], '0')
            self.assertTrue(row['known'])
            self.assertTrue(row['complete'])
            if not row['supported']:
                self.assertIsNotNone(row['reason'])

    def test_missing_inventory_is_unknown_not_zero_stock(self):
        body = role()
        body['role'].pop('items')
        body['role'].pop('expireItems')
        value = inventory(body)
        self.assertEqual(value['quantity'], '0')
        self.assertFalse(value['known'])
        self.assertFalse(value['complete'])
        self.assertIsNone(value['regularQuantity'])

    def test_known_positive_lower_bound_survives_missing_source(self):
        body = role(9)
        body['role'].pop('expireItems')
        value = inventory(body)
        self.assertEqual(value['quantity'], '9')
        self.assertTrue(value['known'])
        self.assertFalse(value['complete'])
        self.assertTrue(value['lowerBound'])

    def test_expiring_material_clock_units_and_invalid_rows(self):
        body = role(3)
        body['role']['expireItems'] = {
            '1': {'itemId': 1001, 'id': 1, 'quantity': 4, 'expire': NOW//1000 + 1},
            '2': {'itemId': 1001, 'id': 2, 'quantity': 100, 'expire': NOW//1000},
            '3': {'itemId': 1001, 'quantity': True, 'expire': 0},
        }
        value = inventory(body)
        self.assertEqual(value['quantity'], '7')
        self.assertEqual(value['knownExpiringQuantity'], '4')
        self.assertFalse(value['complete'])
        self.assertEqual(value['expireItemsState'], 'partial')

    def test_bad_ext_and_overflow_cannot_create_available_stock(self):
        for ext in ('{"expireTime":1,"expireTime":9999999999}', '{bad', {'expireTime': True}):
            body = role()
            body['role']['items']['1001']['ext'] = ext
            self.assertFalse(inventory(body)['known'])
        body = role(MAX_COUNT)
        body['role']['expireItems'] = {'1': {'itemId': 1001, 'quantity': 1, 'expire': 0}}
        self.assertFalse(inventory(body)['known'])

    def test_missing_or_invalid_server_clock_is_unknown(self):
        for now in (None, True, 0, -1, 1.0, float('inf')):
            self.assertFalse(inventory(role(), now=now)['known'])

    def test_role_and_provider_mismatches_reject(self):
        for kwargs in ({'expected_role_id': '99'}, {'expected_server_id': 9},
                       {'expected_server_id': True}, {'provider': 'unadapted'}):
            with self.assertRaises(GameError):
                item_use_view(role(), server_time_ms=NOW, **kwargs)


class ItemReceiptTest(unittest.TestCase):
    def test_inventory_loss_without_execution_receipt_is_not_confirmation(self):
        before, after = inventory(role(10)), inventory(role(0))
        for response in ({}, {'reward': []}, {'result': []}, {'result': [{}]}):
            self.assertFalse(verify_item_use(recruit(10), response, before, after)['confirmed'])

    def test_refunded_material_receipt_confirms_without_net_asset_claim(self):
        value = verify_item_use(recruit(10), receipt('hero_recruit', 10),
                                inventory(role(20)), inventory(role(30)))
        self.assertTrue(value['confirmed'])
        self.assertFalse(value['assetVerified'])
        self.assertEqual(value['inventoryDelta'], '10')
        self.assertEqual(value['evidenceSource'], 'recruit_reward_receipt')

    def test_native_reward_array_confirms_when_legacy_result_is_empty(self):
        # This independent wire-shape regression failed before the fix. A
        # decreasing inventory is deliberately unnecessary execution evidence.
        for number in (1, 10):
            body = {'reward': [{'type': 2, 'itemId': 301, 'value': 1}
                               for _ in range(number)], 'result': [], 'cDTime': 0}
            result = verify_item_use(recruit(number), body,
                                     inventory(role(20)), inventory(role(20)))
            self.assertTrue(result['confirmed'])
            self.assertFalse(result['assetVerified'])
            self.assertEqual(result['receipt']['rowCount'], number)

    def test_ui_result_field_without_native_reward_never_confirms(self):
        legacy = [{'type': 2, 'itemId': 301, 'value': 1}]
        for body in ({'result': legacy}, {'result': legacy, 'reward': []},
                     {'result': legacy, 'reward': None}, {'result': legacy, 'reward': [{}]}):
            result = verify_item_use(recruit(), body,
                                     inventory(role(20)), inventory(role(19)))
            self.assertFalse(result['confirmed'])

    def test_valid_openbox_reward_receipt_has_distinct_evidence(self):
        action = {'itemId': 2001, 'number': 10, 'command': 'item_openbox',
                  'params': {'itemId': 2001, 'number': 10}}
        result = verify_item_use(action, receipt('item_openbox', 10),
                                 inventory(role(20), 2001), inventory(role(10), 2001))
        self.assertTrue(result['confirmed'])
        self.assertTrue(result['assetVerified'])
        self.assertEqual(result['receipt']['rowCount'], 1)
        self.assertEqual(len(result['receipt']['digest']), 64)

    def test_bad_action_or_malformed_receipt_never_confirms(self):
        inv = inventory(role())
        invalid = ({'reward': [{'type': 2, 'itemId': 301, 'value': True}]},
                   {'reward': [{'type': 2, 'itemId': 0, 'value': 1}]},
                   {'reward': [{'type': True, 'itemId': 301, 'value': 1}]},
                   {'reward': [{'type': 2, 'itemId': 301, 'value': '1'}]},
                   {'reward': [{'type': 2, 'itemId': 301, 'value': 1}] * 10},
                   {**receipt('hero_recruit', 1), 'code': True},
                   {**receipt('hero_recruit', 1), 'code': 400})
        for response in invalid:
            self.assertFalse(verify_item_use(recruit(), response, inv, inv)['confirmed'])
        action = recruit()
        action['number'] = 10
        self.assertFalse(verify_item_use(action, receipt('hero_recruit', 1), inv, inv)['confirmed'])


class ItemUseRuntimeTest(unittest.IsolatedAsyncioTestCase):
    def view(self, runner):
        return runner.store.setting('itemUse:' + ACCOUNT)

    def history(self, runner):
        return runner.store.setting('itemUseHistory:' + ACCOUNT)

    async def test_read_only_never_creates_intent_or_writes(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        await run(runner, client, execute=False)
        self.assertEqual(client.writes(), [])
        self.assertIsNone(self.history(runner))
        self.assertEqual(self.view(runner)['status'], 'read')

    async def test_recruit_ten_first_then_single_remainders_for_all_providers(self):
        for provider in ('cs', 'wushuang', 'dream'):
            runner = FakeRunner()
            client = FakeClient(runner)
            await run(runner, client, {'1001': '23'}, provider=provider)
            self.assertEqual([params['recruitNumber'] for _, params in client.writes()], [10, 10, 1, 1, 1])
            view = self.view(runner)
            self.assertEqual(view['submittedQuantities'], {'1001': '23'})
            self.assertEqual(view['confirmedQuantities'], {'1001': '23'})
            self.assertEqual(view['status'], 'done')
            self.assertEqual(client.reads, len(client.writes()) + 1)

    async def test_boxes_never_exceed_ten_or_fresh_inventory(self):
        runner = FakeRunner()
        client = FakeClient(runner, role(13))
        await run(runner, client, {'2002': '25'})
        self.assertEqual(client.writes(), [('item_openbox', {'itemId': 2002, 'number': 10}),
                                          ('item_openbox', {'itemId': 2002, 'number': 3})])
        self.assertEqual(self.view(runner)['confirmedQuantities'], {'2002': '13'})
        self.assertEqual(self.view(runner)['blocked'][0]['reason'], 'materials_exhausted')

    async def test_queue_role_read_is_reused_and_no_fixed_batch_delay(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        initial = await client.request('role_getroleinfo', {})
        with patch('item_use.asyncio.sleep', side_effect=AssertionError('unnecessary batch delay')):
            await run_items(runner, 'job-1', ACCOUNT, client, credentials(), {},
                            {'roleId': ROLE_ID, 'serverId': SERVER_ID, 'sessionProvider': 'cs'},
                            execute=True, options={'quantities': {'1001': '20'}},
                            initial_snapshot=(initial, {'roleId': ROLE_ID, 'serverId': SERVER_ID}, 0))
        self.assertEqual(len(client.writes()), 2)
        self.assertEqual(client.reads, 3)
        self.assertEqual(self.view(runner)['confirmedQuantities'], {'1001': '20'})

    async def test_manual_queue_reuses_token_and_only_refreshes_a_failed_initial_read(self):
        from jobs import Runner
        for failure in (None, 'initial_auth', 'write_auth', 'network'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                store = Store(folder)
                saved = {**credentials(), 'auth': {'id': 'offline-user'}}
                aid = store.save_account('offline', '创世', 'offline', saved, 'offline')
                store.mark_account(aid, 'verified', {'roleId': ROLE_ID, 'serverId': SERVER_ID})
                refresh = AsyncMock(return_value={**saved, 'roleToken': 'OFFLINE-REFRESHED'})
                calls = []
                body = role(20)

                class Client:
                    server_time_ms = NOW
                    def __init__(self, value): self.value = value
                    async def __aenter__(self): return self
                    async def __aexit__(self, *_): pass
                    async def request(self, command, params):
                        calls.append(command)
                        if command == 'role_getroleinfo':
                            if failure == 'initial_auth' and self.value['roleToken'] != 'OFFLINE-REFRESHED':
                                raise GameError('authentication')
                            if failure == 'network': raise GameError('network')
                            return deepcopy(body)
                        if failure == 'write_auth': raise GameError('authentication')
                        body['role']['items']['1001']['quantity'] -= params['recruitNumber']
                        return receipt(command, params['recruitNumber'])

                runner = Runner(store, items_factory=Client, refresh=refresh)
                try:
                    job = runner.create('items_use', [aid], {'quantities': {'1001': '10'}})
                    await runner.tasks[job]
                    self.assertEqual(refresh.await_count, int(failure == 'initial_auth'))
                    self.assertEqual(calls.count('hero_recruit'), 0 if failure == 'network' else 1)
                    if failure in (None, 'initial_auth'):
                        self.assertEqual(calls.count('role_getroleinfo'), 3 if failure else 2)
                        self.assertEqual(store.setting('itemUse:' + aid)['status'], 'done')
                    if failure == 'write_auth':
                        self.assertEqual(store.setting('itemUseHistory:' + aid)['entries'][0]['status'], 'uncertain')
                finally:
                    await runner.close()
                    store.db.close()

    async def test_rewards_refund_does_not_extend_requested_budget(self):
        runner = FakeRunner()
        client = FakeClient(runner, role(20))
        client.refund = 2
        await run(runner, client, {'1001': 20})
        self.assertEqual(len(client.writes()), 2)
        self.assertEqual(client.body['role']['items']['1001']['quantity'], 40)
        self.assertEqual(self.view(runner)['confirmedQuantities'], {'1001': '20'})
        self.assertFalse(self.view(runner)['lastAction']['assetVerified'])

    async def test_positive_partial_inventory_is_a_safe_bound(self):
        runner = FakeRunner()
        body = role(2)
        body['role'].pop('expireItems')
        client = FakeClient(runner, body)
        await run(runner, client, {'1001': 100})
        self.assertEqual(len(client.writes()), 2)
        self.assertEqual(self.view(runner)['confirmedQuantities'], {'1001': '2'})
        self.assertFalse(self.view(runner)['lastAction']['assetVerified'])

    async def test_unknown_inventory_never_dispatches(self):
        runner = FakeRunner()
        body = role()
        body['role'].pop('items')
        body['role'].pop('expireItems')
        client = FakeClient(runner, body)
        await run(runner, client, {'1001': 1})
        self.assertEqual(client.writes(), [])
        self.assertEqual(self.view(runner)['status'], 'partial')

    async def test_max_actions_and_huge_inventory_remain_bounded(self):
        runner = FakeRunner()
        client = FakeClient(runner, role(2**200))
        await run(runner, client, {'2001': str(2**200)}, maxActions=2)
        self.assertEqual(len(client.writes()), 2)
        self.assertEqual(self.view(runner)['submittedQuantities'], {'2001': '20'})
        self.assertEqual(self.view(runner)['blocked'][-1]['reason'], 'max_actions_reached')

    async def test_reentering_same_job_does_not_repeat_confirmed_budget(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        await run(runner, client, {'2001': 10})
        await run(runner, client, {'2001': 10})
        self.assertEqual(len(client.writes()), 1)

    async def test_unknown_send_results_block_new_jobs_without_replay(self):
        for kind in ('uncertain', 'disconnected', 'network', 'protocol'):
            runner = FakeRunner()
            client = FakeClient(runner)
            async def fail(*_):
                raise GameError(kind)
            client.write_handler = fail
            with self.assertRaises(GameError) as caught:
                await run(runner, client, {'1001': 20})
            self.assertEqual(caught.exception.kind, 'uncertain')
            client.write_handler = None
            await run(runner, client, {'2001': 10}, job_id='job-2')
            self.assertEqual(len(client.writes()), 1)
            self.assertEqual(self.view(runner)['blocked'][0]['reason'], 'previous_attempt_unresolved')

    async def test_receipt_schema_fix_does_not_unlock_a_historical_missing_receipt(self):
        runner = FakeRunner()
        client = FakeClient(runner, role(20))
        await run(runner, client, {'1001': 1})
        history = self.history(runner)
        row = history['entries'][0]
        row.update(status='uncertain', reason='execution_receipt_missing')
        for field in ('confirmed', 'receipt', 'evidenceSource', 'assetVerified',
                      'inventoryDelta', 'cooldownUntil', 'cooldownSource', 'cooldownSeconds'):
            row.pop(field, None)
        runner.store.set_setting('itemUseHistory:' + ACCOUNT, history)
        # A current valid reward parser plus an observed one-ticket decrease
        # cannot reconstruct a lost response, nor authorize a replacement use.
        await run(runner, client, {'1001': 1})
        await run(runner, client, {'1001': 10}, job_id='explicit-new-job')
        self.assertEqual(len(client.writes()), 1)
        self.assertEqual(self.history(runner), history)
        self.assertEqual(self.view(runner)['status'], 'uncertain')
        self.assertEqual(self.view(runner)['blocked'][0]['status'], 'uncertain')

    async def test_inventory_loss_without_receipt_stops_after_one_batch(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        async def no_evidence(command, params):
            client.body['role']['items']['1001']['quantity'] -= params['recruitNumber']
            return {'cDTime': 0}
        client.write_handler = no_evidence
        with self.assertRaises(GameError):
            await run(runner, client, {'1001': 20})
        self.assertEqual(len(client.writes()), 1)
        self.assertEqual(self.history(runner)['entries'][0]['reason'], 'execution_receipt_missing')

    async def test_explicit_rejection_is_terminal_and_not_resent_within_job(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        async def rejected(*_):
            raise GameError('rejected', 400)
        client.write_handler = rejected
        await run(runner, client, {'1001': 10})
        await run(runner, client, {'1001': 10})
        self.assertEqual(len(client.writes()), 1)
        self.assertEqual(self.history(runner)['entries'][0]['status'], 'rejected')

    async def test_control_revision_during_read_forces_new_inventory_before_send(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        async def changed(reads):
            if reads == 1:
                runner.control_versions['job-1'] = 1
                client.body['role']['items']['1001']['quantity'] = 1
        client.read_handler = changed
        await run(runner, client, {'1001': 20})
        self.assertEqual(client.writes(), [('hero_recruit', {'recruitNumber': 1, 'recruitType': 1, 'byClub': False})])

    async def test_pause_before_dispatch_discards_pre_pause_inventory(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        paused, resume = asyncio.Event(), asyncio.Event()
        async def pause(checkpoints):
            if checkpoints == 2:
                paused.set()
                await resume.wait()
        runner.on_checkpoint = pause
        task = asyncio.create_task(run(runner, client, {'1001': 20}))
        try:
            await asyncio.wait_for(paused.wait(), 2)
            self.assertEqual(client.writes(), [])
            client.body['role']['items']['1001']['quantity'] = 2
            runner.control_versions['job-1'] = 1
            resume.set()
            await asyncio.wait_for(task, 2)
            self.assertEqual([params['recruitNumber'] for _, params in client.writes()], [1, 1])
        finally:
            resume.set()
            if not task.done():
                task.cancel()

    async def test_pause_after_response_verifies_before_any_next_write(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        paused, resume = asyncio.Event(), asyncio.Event()
        async def pause(checkpoints):
            if checkpoints == 4:
                paused.set()
                await resume.wait()
        runner.on_checkpoint = pause
        task = asyncio.create_task(run(runner, client, {'1001': 20}))
        try:
            await asyncio.wait_for(paused.wait(), 2)
            self.assertEqual(len(client.writes()), 1)
            self.assertEqual(self.history(runner)['entries'][0]['status'], 'in_flight')
            client.body['role']['items']['1001']['quantity'] = 0
            runner.control_versions['job-1'] = 1
            resume.set()
            await asyncio.wait_for(task, 2)
            self.assertEqual(len(client.writes()), 1)
            self.assertEqual(self.history(runner)['entries'][0]['status'], 'confirmed')
            self.assertEqual(self.view(runner)['status'], 'partial')
        finally:
            resume.set()
            if not task.done():
                task.cancel()

    async def test_response_cooldown_survives_an_explicit_new_job(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        sent = []
        async def delayed(command, params):
            sent.append(time.monotonic())
            return {**receipt(command, params['number']), 'openCDTime': .2}
        client.write_handler = delayed
        await run(runner, client, {'2001': 1})
        await run(runner, client, {'2001': 1}, job_id='job-2')
        self.assertGreaterEqual(sent[1] - sent[0], .19)
        self.assertEqual(self.view(runner)['lastAction']['cooldownSeconds'], .2)

    async def test_wrong_identity_before_send_has_no_intent(self):
        runner = FakeRunner()
        body = role()
        body['role']['roleId'] = 99
        client = FakeClient(runner, body)
        with self.assertRaises(GameError):
            await run(runner, client, {'1001': 10})
        self.assertEqual(client.writes(), [])
        self.assertIsNone(self.history(runner))

    async def test_wrong_identity_after_send_is_unknown_and_blocks(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        async def switched(command, params):
            client.body['role']['roleId'] = 99
            return receipt(command, params['recruitNumber'])
        client.write_handler = switched
        with self.assertRaises(GameError):
            await run(runner, client, {'1001': 20})
        self.assertEqual(len(client.writes()), 1)
        self.assertEqual(self.history(runner)['entries'][0]['reason'], 'after_state_unavailable')

    async def test_stop_before_send_has_no_ledger_or_consumption(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        runner.stopped = True
        with self.assertRaises(WorkflowStopRequested):
            await run(runner, client, {'1001': 10})
        self.assertEqual(client.writes(), [])
        self.assertIsNone(self.history(runner))

    async def test_stop_after_send_persists_interrupted_and_no_replay(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        async def stop(command, params):
            runner.stopped = True
            return receipt(command, params['recruitNumber'])
        client.write_handler = stop
        with self.assertRaises(WorkflowStopRequested):
            await run(runner, client, {'1001': 20})
        self.assertEqual(self.history(runner)['entries'][0]['status'], 'interrupted')
        runner.stopped = False
        client.write_handler = None
        await run(runner, client, {'1001': 20}, job_id='job-2')
        self.assertEqual(len(client.writes()), 1)

    async def test_cancel_during_write_retains_blocking_intent(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        async def cancel(*_):
            raise asyncio.CancelledError()
        client.write_handler = cancel
        with self.assertRaises(asyncio.CancelledError):
            await run(runner, client, {'1001': 20})
        self.assertEqual(self.history(runner)['entries'][0]['status'], 'interrupted')

    async def test_after_read_failure_and_invalid_cooldown_do_not_retry(self):
        for cooldown in (None, True, -1, float('nan'), '0', 3601):
            runner = FakeRunner()
            client = FakeClient(runner)
            async def bad_cd(command, params):
                return {**receipt(command, params['recruitNumber']), 'cDTime': cooldown}
            client.write_handler = bad_cd
            with self.assertRaises(GameError):
                await run(runner, client, {'1001': 20})
            self.assertEqual(len(client.writes()), 1)
            self.assertEqual(self.history(runner)['entries'][0]['reason'], 'cooldown_invalid')
        runner = FakeRunner()
        client = FakeClient(runner)
        async def fail_after(reads):
            if reads > 1:
                raise OSError('offline read failed')
        client.read_handler = fail_after
        with self.assertRaises(GameError):
            await run(runner, client, {'1001': 20})
        self.assertEqual(len(client.writes()), 1)

    async def test_audited_missing_cooldown_default_is_zero(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        async def no_cd(command, params):
            value = receipt(command, params['recruitNumber'])
            value.pop('cDTime')
            return value
        client.write_handler = no_cd
        await run(runner, client, {'1001': 10})
        self.assertEqual(self.view(runner)['lastAction']['cooldownSource'], 'audited_schema_default')

    async def test_corrupt_or_different_origin_ledger_never_resets_itself(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        await run(runner, client, {'1001': 10})
        saved = self.history(runner)
        for mutation in ('originDigest', 'provider', 'roleId', 'serverId'):
            broken = deepcopy(saved)
            broken[mutation] = 'other'
            runner.store.set_setting('itemUseHistory:' + ACCOUNT, broken)
            await run(runner, client, {'2001': 10}, job_id='job-2')
            self.assertEqual(len(client.writes()), 1)
            self.assertEqual(self.view(runner)['blocked'], [{'reason': 'history_invalid'}])
            self.assertEqual(self.history(runner), broken)

    async def test_public_history_whitelist_excludes_internal_and_extra_fields(self):
        runner = FakeRunner()
        client = FakeClient(runner)
        await run(runner, client, {'1001': 10})
        value = self.history(runner)
        entry = value['entries'][0]
        entry.update(originDigest='private-digest', credentials={'secret': 'private'}, arbitrary='private')
        entry['receipt']['auth'] = {'private': True}
        entry['beforeInventory']['credentials'] = {'private': True}
        runner.store.set_setting('itemUseHistory:' + ACCOUNT, value)
        await run(runner, client, {'1001': 10})
        public = self.view(runner)
        serialized = str(public)
        self.assertNotIn('private', serialized)
        self.assertNotIn('originDigest', serialized)
        self.assertNotIn('params', public['lastAction'])
        self.assertNotIn('beforeInventory', public['lastAction'])

    async def test_real_store_restart_retains_uncertainty_and_recovery_is_read_only(self):
        directory = Path(__file__).resolve().parents[1] / 'work'
        directory.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='item-use-test-', dir=directory) as temp:
            store = Store(temp)
            runner = FakeRunner(store)
            client = FakeClient(runner)
            async def unknown(*_):
                raise GameError('uncertain')
            client.write_handler = unknown
            with self.assertRaises(GameError):
                await run(runner, client, {'1001': 20})
            value = store.setting('itemUseHistory:' + ACCOUNT)
            value['entries'][0]['status'] = 'in_flight'
            store.set_setting('itemUseHistory:' + ACCOUNT, value)
            public = store.setting('itemUse:' + ACCOUNT)
            public['status'] = 'running'
            public['lastAction']['status'] = 'in_flight'
            store.set_setting('itemUse:' + ACCOUNT, public)
            store.db.close()
            store = Store(temp)
            mark_items_interrupted(store, ACCOUNT)
            self.assertEqual(store.setting('itemUseHistory:' + ACCOUNT)['entries'][0]['status'], 'interrupted')
            self.assertEqual(store.setting('itemUse:' + ACCOUNT)['status'], 'interrupted')
            new_runner = FakeRunner(store)
            new_client = FakeClient(new_runner)
            await run(new_runner, new_client, {'2001': 10}, job_id='after-restart')
            self.assertEqual(new_client.writes(), [])
            self.assertEqual(store.setting('itemUse:' + ACCOUNT)['blocked'][0]['reason'], 'previous_attempt_unresolved')
            store.db.close()


if __name__ == '__main__':
    unittest.main()
