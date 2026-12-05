"""Asset transport/task/API integration, using fixtures and no sockets."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import assets_task
import jobs
import protocol
from app import make_app
from assets_client import AssetsReadClient, DreamAssetsReadClient, assets_client
from assets_task import inspect_assets
from game_client import GameClient, GameError, role_summary
from jobs import Runner
from session_hub import SessionHub
from storage import Store


GAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想'}
SECRETS = ('ROLE-UKEY-DECOY', 'ROLE-AUTH-DECOY', 'ROLE-PASSWORD-DECOY',
           'TOKEN-DO-NOT-RETURN', 'ITEM-EXT-DECOY', 'SEED-DO-NOT-RETURN')


def snapshot(role_id=42, *, quantity=9):
    return {'role': {'roleId': role_id, 'serverId': 1, 'name': 'offline assets',
        'uKey': SECRETS[0], 'auth': {'ticket': SECRETS[1]}, 'password': SECRETS[2],
        'heroes': {'101': {'heroId': 101, 'artifactId': 1101, 'pearlId': 0,
            'equipment': {'1': {'equipId': 5001, 'level': 4000, 'curQuenchId': 0,
                'quenchTimes': 100, 'quenchTimes2': 0, 'seed': 123456789,
                'uKey': SECRETS[0], 'quenches': {'1': {'attrId': 1, 'colorId': 5,
                    'attrNum': 80, 'allAttrNum': 80000, 'isLocked': False,
                    'seed': SECRETS[5]}}, 'quenches2': {}}}}},
        'items': {'1101': {'itemId': 1101, 'quantity': quantity, 'ext': SECRETS[4]}},
        'expireItems': {}, 'pack': {},
        'artifactBooks': {'1': {'artifactId': 1101, 'claimedStar': 0}},
        'artifactBook': {}, 'pearlMap': {}}}


def creds(provider='cs'):
    return {'sessionProvider': provider, 'serverId': 1, 'url': 'ws://offline.invalid/agent',
            'roleToken': SECRETS[3], 'version': 'fixture', 'extras': {}}


def reference_entry(label, **changes):
    return {'metadataOnly': True, 'current': False,
        'items': {'1101': {'name': label + '-item', 'quality': 6, 'password': SECRETS[2]}},
        'artifacts': {'1101': {'name': label + '-artifact'}},
        'heroes': {'101': {'name': label + '-hero'}}, **changes}


class AssetsTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_hub_normalizes_each_provider_and_local_wire_uses_x_lx_and_dream_signing(self):
        for provider in GAMES:
            with self.subTest(provider=provider):
                hub = SessionHub()
                raw = {**creds(provider), 'encoding': 'lx' if provider != 'wushuang' else 'x',
                       'signing': provider != 'dream'}
                before = deepcopy(raw)
                client = hub.assets_client(raw)
                self.assertIsInstance(client, DreamAssetsReadClient if provider == 'dream' else AssetsReadClient)
                self.assertEqual(client.credentials, hub._client_credentials(raw))
                self.assertEqual(raw, before)
                self.assertEqual(client.credentials['encoding'], 'lx' if provider == 'wushuang' else 'x')
                self.assertIs(client.credentials['signing'], provider == 'dream')
                params = hub.role_params(raw)
                self.assertEqual(params['platformExt'], 'h5' if provider == 'wushuang' else 'mix')
                if provider == 'dream':
                    self.assertEqual(params['clientVersion'], client.credentials['clientVersion'])
                frames = []

                class LocalWire:
                    closed = False

                    async def send_bytes(self, data):
                        frames.append(data)
                        packet = protocol.wire_decode(data)
                        client.pending[packet['seq']].set_result({'code': 0, 'body': {'role': {'roleId': 42}}})

                client.ws = LocalWire()
                client.tasks = [SimpleNamespace(done=lambda: False)]
                with patch('aiohttp.ClientSession', side_effect=AssertionError('No socket/session may open')):
                    result = await client.request('role_getroleinfo', params)
                self.assertEqual(result['role']['roleId'], 42)
                self.assertEqual(len(frames), 1)
                self.assertEqual(frames[0][:2], b'pl' if provider == 'wushuang' else b'px')
                packet = protocol.wire_decode(frames[0])
                self.assertEqual(packet['cmd'], 'role_getroleinfo')
                self.assertEqual(protocol.decode(packet['body']), params)
                self.assertEqual('sign' in packet, provider == 'dream')
                self.assertEqual(client.pending, {})

    async def test_writes_and_wrong_role_parameters_never_reach_transport(self):
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in GAMES:
                hub = SessionHub()
                client = hub.assets_client(creds(provider))
                params = hub.role_params(creds(provider))
                invalid = [('system_claimhangupreward', {}), ('legion_signin', {}),
                    ('system_getdatabundlever', {'isAudit': False}),
                    ('equipment_quench', {}), ('equipment_confirm', {}),
                    ('equipment_updatequenchlock', {}), ('item_use', {}),
                    ('role_getroleinfo', None), ('role_getroleinfo', {}),
                    ('role_getroleinfo', {**params, 'inviteUid': False}),
                    ('role_getroleinfo', {**params, 'unexpected': 1})]
                for command, values in invalid:
                    with self.subTest(provider=provider, command=command, values=values):
                        with self.assertRaises(GameError):
                            await client.request(command, values)
            wire.assert_not_awaited()
        with self.assertRaises(GameError):
            assets_client({'sessionProvider': 'unknown'})

    async def test_assets_factory_defaults_to_hub_and_explicit_injection_keeps_priority(self):
        runner = Runner(None)
        self.assertEqual(runner.assets_factory, runner.hub.assets_client)
        normal = lambda value: None
        assets = lambda value: None
        self.assertIs(Runner(None, client_factory=normal).assets_factory, normal)
        self.assertIs(Runner(None, client_factory=normal, assets_factory=assets).assets_factory, assets)


class AssetsSummaryTest(unittest.TestCase):
    def inspect(self, body=None, provider='cs', reference=None):
        body = snapshot() if body is None else body
        return inspect_assets(body, provider=provider, summary=role_summary(body),
                              server_time_ms=1792800000000, reference={} if reference is None else reference)

    def test_only_allowlisted_parser_fields_leave_aggregation(self):
        body = snapshot()
        before = deepcopy(body)
        value = self.inspect(body)
        self.assertEqual(body, before)
        self.assertTrue(value['readOnly'])
        self.assertEqual(value['role']['roleId'], '42')
        self.assertTrue(value['items']['readOnly'])
        self.assertTrue(value['fish']['read_only'])
        self.assertTrue(value['refining']['readOnly'])
        serialized = json.dumps(value, ensure_ascii=False, allow_nan=False)
        for secret in (*SECRETS, '123456789'):
            self.assertNotIn(secret, serialized)
        for key in ('"uKey":', '"auth":', '"password":', '"ext":', '"seed":'):
            self.assertNotIn(key, serialized)

    def test_missing_maps_are_kept_unknown_in_all_three_summaries(self):
        value = self.inspect({'role': {'roleId': 42}})
        self.assertEqual(value['items']['sources']['items'], {'state': 'missing', 'entryCount': None})
        self.assertEqual(value['items']['sources']['pack']['entryCount'], None)
        self.assertIsNone(value['fish']['inventory'])
        self.assertIsNone(value['fish']['equipment'])
        self.assertIsNone(value['refining']['counts']['heroes'])
        self.assertIsNone(value['refining']['counts']['slots'])
        self.assertEqual(value['refining']['status'], 'unknown')

    def test_large_quantities_keep_exact_decimal_strings_across_item_and_fish_views(self):
        huge = 2 ** 53 + 93
        value = self.inspect(snapshot(quantity=huge))
        self.assertEqual(value['items']['items'][0]['quantity'], str(huge))
        self.assertEqual(value['fish']['inventory'][0]['quantity'], str(huge))
        self.assertEqual(value['fish']['inventory'][0]['plain_quantity'], str(huge))
        self.assertEqual(json.loads(json.dumps(value))['items']['items'][0]['quantity'], str(huge))
        safe = self.inspect(snapshot(quantity=2 ** 53 - 1))
        self.assertIs(type(safe['items']['items'][0]['quantity']), int)

    def test_display_names_require_explicit_metadata_only_and_noncurrent_flags(self):
        for changes in ({'metadataOnly': False}, {'metadataOnly': 1}, {'metadataOnly': 'true'},
                        {'current': True}, {'current': 0}, {'current': None}):
            with self.subTest(changes=changes):
                value = self.inspect(reference={'cs': reference_entry('blocked', **changes)})
                self.assertFalse(value['nameReferenceAvailable'])
                self.assertNotIn('displayName', value['items']['items'][0])
                self.assertNotIn('displayName', value['fish']['inventory'][0])
                self.assertNotIn('heroDisplayName', value['refining']['rows'][0])

    def test_names_are_provider_scoped_display_metadata_without_cross_provider_fallback(self):
        reference = {'cs': reference_entry('cs'), 'wushuang': reference_entry('ws')}
        before = deepcopy(reference)
        for provider, label in (('cs', 'cs'), ('wushuang', 'ws')):
            value = self.inspect(provider=provider, reference=reference)
            self.assertTrue(value['nameReferenceAvailable'])
            self.assertIs(value['nameReferenceCurrent'], False)
            self.assertEqual(value['items']['items'][0]['displayName'], label + '-item')
            self.assertEqual(value['fish']['equipment'][0]['displayName'], label + '-artifact')
            self.assertEqual(value['refining']['rows'][0]['heroDisplayName'], label + '-hero')
            self.assertEqual(value['items']['items'][0]['quantity'], 9)
            self.assertNotIn(SECRETS[2], json.dumps(value))
        dream = self.inspect(provider='dream', reference=reference)
        self.assertFalse(dream['nameReferenceAvailable'])
        self.assertNotIn('displayName', dream['items']['items'][0])
        cs = self.inspect(reference={'wushuang': reference_entry('wrong-provider')})
        self.assertFalse(cs['nameReferenceAvailable'])
        self.assertEqual(reference, before)

    def test_reference_file_root_flags_cannot_authorize_current_game_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            target = folder / 'assets_reference.json'
            valid = {'metadataOnly': True, 'current': False, 'providers': {'cs': reference_entry('cs')}}
            try:
                for changes, allowed in (({}, True), ({'metadataOnly': False}, False),
                                         ({'metadataOnly': 1}, False), ({'current': True}, False),
                                         ({'current': 0}, False), ({'providers': []}, False)):
                    with self.subTest(changes=changes):
                        target.write_text(json.dumps({**valid, **changes}), encoding='utf8')
                        assets_task.display_reference.cache_clear()
                        with patch.object(assets_task, 'Path', return_value=folder / 'assets_task.py'):
                            result = assets_task.display_reference()
                        self.assertEqual(bool(result), allowed)
            finally:
                assets_task.display_reference.cache_clear()


class Scenario:
    def __init__(self, body):
        self.body = deepcopy(body)
        self.calls = []
        self.reads = 0
        self.connections = 0
        self.closed = 0
        self.read_handler = None


class FixtureFactory:
    def __init__(self, scenarios):
        self.scenarios = scenarios

    def __call__(self, credentials):
        scenario = self.scenarios[credentials['fixtureId']]

        class Client:
            server_time_ms = 1792800000000

            async def __aenter__(self):
                scenario.connections += 1
                return self

            async def __aexit__(self, *_):
                scenario.closed += 1

            async def request(self, command, params):
                scenario.calls.append((command, deepcopy(params)))
                if command != 'role_getroleinfo':
                    raise AssertionError('Asset task attempted a non-role command')
                scenario.reads += 1
                body = deepcopy(scenario.body)
                if scenario.read_handler:
                    await scenario.read_handler(scenario.reads, body)
                return body

        return Client()


class FastPacing:
    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        await asyncio.sleep(min(delay, .002))


class AssetsQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.scenarios = {}
        self.forbidden_factories = []

        def forbidden(credentials):
            self.forbidden_factories.append('normal/daily/rewards')
            raise AssertionError('Asset task must use its dedicated factory')

        self.runner = Runner(self.store, client_factory=forbidden, daily_factory=forbidden,
                             rewards_factory=forbidden, assets_factory=FixtureFactory(self.scenarios))
        self.pacing = patch.object(jobs, 'asyncio', FastPacing())
        self.reference = patch.object(assets_task, 'display_reference', return_value={})
        self.pacing.start()
        self.reference.start()

    async def asyncTearDown(self):
        try:
            await self.runner.close()
        finally:
            self.reference.stop()
            self.pacing.stop()
            self.store.db.close()
            self.temp.cleanup()

    def account(self, provider='cs', *, role_id=42, body=None):
        key = str(len(self.scenarios) + 1)
        scenario = Scenario(snapshot(role_id) if body is None else body)
        self.scenarios[key] = scenario
        credentials = {**creds(provider), 'fixtureId': key}
        account = self.store.save_verified_account('assets-' + key, GAMES[provider], 'fixture',
            credentials, role_summary(scenario.body, credentials))
        return account, scenario

    def item(self, job, account):
        return self.store.rows('SELECT * FROM items WHERE job_id=? AND account_id=?', (job, account))[0]

    async def complete(self, job):
        task = self.runner.tasks.get(job)
        if task:
            await asyncio.wait_for(asyncio.shield(task), 2)

    async def wait_until(self, condition):
        async def wait():
            while not condition():
                await asyncio.sleep(.001)
        await asyncio.wait_for(wait(), 2)

    async def test_each_provider_only_reads_role_and_stores_safe_parser_results(self):
        pairs = [self.account(provider, role_id=42 + index) for index, provider in enumerate(GAMES)]
        job = self.runner.create('assets_read', [account for account, _ in pairs])
        await self.complete(job)
        for (provider, (account, scenario)) in zip(GAMES, pairs):
            with self.subTest(provider=provider):
                self.assertEqual(self.item(job, account)['state'], 'done')
                self.assertTrue(scenario.calls)
                self.assertEqual({cmd for cmd, _ in scenario.calls}, {'role_getroleinfo'})
                expected = self.runner.hub.role_params(self.store.account(account)['credentials'])
                self.assertTrue(all(params == expected for _, params in scenario.calls))
                self.assertEqual((scenario.connections, scenario.closed), (1, 1))
                result = self.store.setting('assets:' + account)
                self.assertEqual(result['provider'], provider)
                self.assertTrue(result['readOnly'])
                for secret in SECRETS:
                    self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(self.forbidden_factories, [])

    async def test_read_task_rejects_execution_options_and_unverified_accounts(self):
        account, scenario = self.account()
        for options in ({'consume': True}, {'itemId': 1101}, {'times': 10}):
            with self.assertRaises(ValueError):
                self.runner.create('assets_read', [account], options)
        self.store.mark_account(account, 'awaiting')
        with self.assertRaises(ValueError):
            self.runner.create('assets_read', [account])
        self.assertEqual(scenario.calls, [])
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])

    async def test_pet_snapshot_reuses_role_read_without_additional_commands(self):
        from test_pet_assets import pet_data

        body = snapshot()
        body['role']['petData'] = pet_data()
        account, scenario = self.account(body=body)
        job = self.runner.create('assets_read', [account])
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertEqual([command for command, _ in scenario.calls],
                         ['role_getroleinfo', 'role_getroleinfo'])
        pets = self.store.setting('assets:' + account)['pets']
        self.assertEqual(pets['currentPetUId'], 'fixture-pet-1')
        self.assertEqual(pets['status'], 'known')

    async def test_initial_pause_and_stop_open_no_connection_or_cache(self):
        account, scenario = self.account()
        job = self.runner.create('assets_read', [account])
        self.runner.control(job, 'pause')
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        self.assertEqual(scenario.connections, 0)
        self.runner.control(job, 'stop')
        await self.complete(job)
        self.assertEqual(scenario.calls, [])
        self.assertIsNone(self.store.setting('assets:' + account))
        self.assertEqual(self.item(job, account)['state'], 'stopped')

    async def test_stop_during_asset_read_does_not_publish_the_pending_snapshot(self):
        account, scenario = self.account()
        entered, release = asyncio.Event(), asyncio.Event()

        async def block(number, body):
            if number == 2:
                entered.set()
                await release.wait()

        scenario.read_handler = block
        job = self.runner.create('assets_read', [account])
        await asyncio.wait_for(entered.wait(), 2)
        self.runner.control(job, 'pause')
        release.set()
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        self.assertIsNone(self.store.setting('assets:' + account))
        self.runner.control(job, 'stop')
        await self.complete(job)
        self.assertIsNone(self.store.setting('assets:' + account))
        self.assertEqual(self.item(job, account)['state'], 'stopped')

    async def test_pause_resume_during_read_discards_the_old_quantity(self):
        account, scenario = self.account()
        entered, release = asyncio.Event(), asyncio.Event()

        async def block(number, body):
            if number == 2:
                entered.set()
                await release.wait()

        scenario.read_handler = block
        job = self.runner.create('assets_read', [account])
        await asyncio.wait_for(entered.wait(), 2)
        self.runner.control(job, 'pause')
        scenario.body['role']['items']['1101']['quantity'] = 21
        release.set()
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        self.assertIsNone(self.store.setting('assets:' + account))
        self.runner.control(job, 'run')
        await self.complete(job)
        self.assertGreaterEqual(scenario.reads, 3)
        self.assertEqual(self.store.setting('assets:' + account)['items']['items'][0]['quantity'], 21)

    async def test_brief_pause_resume_inside_a_read_invalidates_that_snapshot(self):
        account, scenario = self.account()
        entered, release = asyncio.Event(), asyncio.Event()

        async def block(number, body):
            if number == 2:
                entered.set()
                await release.wait()

        scenario.read_handler = block
        job = self.runner.create('assets_read', [account])
        await asyncio.wait_for(entered.wait(), 2)
        self.runner.control(job, 'pause')
        self.runner.control(job, 'run')
        scenario.body['role']['items']['1101']['quantity'] = 31
        release.set()
        await self.complete(job)
        self.assertGreaterEqual(scenario.reads, 3)
        self.assertEqual(self.store.setting('assets:' + account)['items']['items'][0]['quantity'], 31)

    async def test_identity_change_during_read_does_not_replace_previous_cache(self):
        for field, value in (('roleId', 43), ('serverId', 2)):
            with self.subTest(field=field):
                account, scenario = self.account(role_id=42 if field == 'roleId' else 44)
                old = {'readOnly': True, 'previous': 'must remain untouched'}
                self.store.set_setting('assets:' + account, old)

                async def change(number, body):
                    if number == 2:
                        body['role'][field] = value

                scenario.read_handler = change
                job = self.runner.create('assets_read', [account])
                await self.complete(job)
                self.assertEqual(self.item(job, account)['state'], 'failed')
                self.assertEqual(self.store.setting('assets:' + account), old)
                self.assertEqual({cmd for cmd, _ in scenario.calls}, {'role_getroleinfo'})

    async def test_both_http_task_entries_return_safe_state_without_starting_a_server(self):
        account, scenario = self.account()
        application = make_app(self.temp.name, {'127.0.0.1'}, {'fixture.invalid'}, store=self.store,
            runner_factory=lambda store, **kwargs: self.runner, session_hub=self.runner.hub)

        def handler(method, path):
            return next(route.handler for route in application.router.routes()
                        if route.method == method and route.resource.canonical == path)

        for path, payload in (('/api/jobs', {'action': 'assets_read', 'accounts': [account]}),
                              ('/api/tasks', {'kind': 'assets_read', 'accountIds': [account]})):
            response = await handler('POST', path)(SimpleNamespace(json=AsyncMock(return_value=payload)))
            self.assertEqual(response.status, 200)
            job = json.loads(response.body)['id']
            await self.complete(job)
            state = await handler('GET', '/api/state')(None)
            text = state.body.decode('utf8')
            data = json.loads(text)
            self.assertTrue(data['assets'][account]['readOnly'])
            self.assertTrue(any(task['action'] == 'assets_read' for task in data['tasks']))
            for secret in SECRETS:
                self.assertNotIn(secret, text)
            self.assertEqual({cmd for cmd, _ in scenario.calls}, {'role_getroleinfo'})
        self.assertEqual(self.forbidden_factories, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
