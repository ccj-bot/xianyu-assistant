"""Real queue and local HTTP routing for Dream-only native Legacy draws.

Only the game transport is replaced. Runner.create, provider validation,
SQLite receipts, the task implementation and HTTP handlers all run normally.
"""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent),
                str(Path(__file__).resolve().parents[1])]

from aiohttp.test_utils import TestClient, TestServer
from app import make_app
from jobs import Runner
from legacy_draw_task import legacy_draw_options
from storage import Store
from test_legacy_draw_task import NativeState, WRITES


GAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想', 'dianfeng': '巅峰'}


class OfflineHub:
    cs_login = object()

    @staticmethod
    def provider(credentials):
        return credentials['sessionProvider']

    @staticmethod
    def role_params(_):
        return {}

    @staticmethod
    def refuse(*_, **__):
        raise AssertionError('a live or generic game transport was constructed')

    async def refresh(self, credentials):
        return dict(credentials)


class DrawFactory:
    def __init__(self):
        self.scenario = None
        self.providers = []
        self.entered = self.closed = 0

    def __call__(self, credentials):
        factory, scenario = self, self.scenario
        self.providers.append(credentials['sessionProvider'])
        if scenario is None:
            raise AssertionError('unexpected task dispatch')

        class Client:
            server_time_ms = scenario.server_time_ms

            async def __aenter__(self):
                factory.entered += 1
                return self

            async def __aexit__(self, *_):
                factory.closed += 1

            async def request(self, command, params):
                return await scenario.request(command, params)

        return Client()


class OfflineRunner(Runner):
    async def scheduler(self):
        await asyncio.Event().wait()


class DrawIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='legacy-draw-integration-')
        self.store = Store(self.temp.name)
        self.accounts = {}
        for provider, game in GAMES.items():
            self.accounts[provider] = self.store.save_verified_account(
                '离线' + game, game, '离线',
                {'url': 'ws://draw-fixture.invalid/agent', 'roleToken': 'OFFLINE_ONLY',
                 'sessionProvider': provider, 'serverId': 1},
                {'roleId': '42', 'serverId': 1, 'sessionProvider': provider})
        self.factory = DrawFactory()
        self.hub = OfflineHub()

        def runner_factory(store, *, session_hub):
            return OfflineRunner(store, session_hub=session_hub,
                client_factory=self.hub.refuse, salt_factory=self.hub.refuse,
                club_factory=self.hub.refuse, legacy_draw_factory=self.factory)

        self.hosts = set()
        self.app = make_app(self.temp.name, {'127.0.0.1'}, self.hosts,
                            store=self.store, runner_factory=runner_factory,
                            session_hub=self.hub)
        self.runner = self.app['runner']
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hosts.add(self.client.server.host + ':' + str(self.client.server.port))

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    def scenario(self, **options):
        self.factory.scenario = NativeState(
            self.store, account_id=self.accounts['dream'], **options)
        return self.factory.scenario

    async def finished(self, job_id):
        task = self.runner.tasks.get(job_id)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), 3)
        rows = self.store.rows('SELECT * FROM items WHERE job_id=?', (job_id,))
        self.assertEqual(len(rows), 1)
        self.assertNotIn(rows[0]['state'], ('queued', 'running'))
        return rows[0]

    def writes(self, scenario):
        return [row for row in scenario.calls if row[0] in WRITES]

    async def post_job(self, options=None, *, provider='dream', account=None, task_alias=False):
        endpoint = '/api/tasks' if task_alias else '/api/jobs'
        payload = ({'kind': 'cultivation_draw', 'accountIds': [account or self.accounts[provider]]}
                   if task_alias else
                   {'action': 'cultivation_draw', 'accounts': [account or self.accounts[provider]]})
        payload['options'] = {} if options is None else options
        return await self.client.post(endpoint + '?provider=' + provider, json=payload)

    async def test_runner_create_dispatches_dedicated_factory_and_confirms_real_draws(self):
        scenario = self.scenario()
        job = self.runner.create('cultivation_draw', [self.accounts['dream']], {'drawCount': 11})
        item = await self.finished(job)
        self.assertEqual(item['state'], 'done')
        self.assertEqual(self.writes(scenario), [
            ('legacy_create', {'num': 10}), ('legacy_create', {'num': 1})])
        self.assertEqual(self.factory.providers, ['dream'])
        self.assertEqual(self.factory.entered, self.factory.closed)
        self.assertEqual(self.store.setting('cultivation:' + self.accounts['dream'])['draws'], 11)
        self.assertEqual(self.store.setting('cultivationAttempt:' + self.accounts['dream'])['status'], 'confirmed')
        self.assertEqual(self.store.rows('SELECT action FROM jobs WHERE id=?', (job,)),
                         [{'action': 'cultivation_draw'}])

    async def test_runner_rejects_every_other_provider_before_queue_and_session_access(self):
        with patch.object(self.store, 'account', side_effect=AssertionError('must reject before decryption')):
            for provider in ('cs', 'wushuang', 'dianfeng'):
                for chosen in ([self.accounts[provider]],
                               [self.accounts['dream'], self.accounts[provider]]):
                    with self.subTest(provider=provider, count=len(chosen)), self.assertRaisesRegex(ValueError, '尚未开放'):
                        self.runner.create('cultivation_draw', chosen, {})
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.factory.providers, [])

    async def test_runner_waiting_continues_upgrade_without_reissuing_it(self):
        scenario = self.scenario(level=9, exp=1000000)
        first = self.runner.create('cultivation_draw', [self.accounts['dream']],
                                   {'drawCount': 1, 'maxDiamondSpeedup': 0})
        self.assertEqual((await self.finished(first))['state'], 'waiting')
        self.assertEqual(self.writes(scenario), [('legacy_upgradecreatelevel', {})])
        second = self.runner.create('cultivation_draw', [self.accounts['dream']], {'drawCount': 1})
        self.assertEqual((await self.finished(second))['state'], 'done')
        self.assertEqual([name for name, _ in self.writes(scenario)],
                         ['legacy_upgradecreatelevel', 'legacy_speedcreatelevel', 'legacy_create'])

    async def test_runner_unknown_receipt_is_durable_and_next_job_does_not_replay(self):
        scenario = self.scenario(fail='network')
        for _ in range(2):
            job = self.runner.create('cultivation_draw', [self.accounts['dream']], {'drawCount': 1})
            self.assertEqual((await self.finished(job))['state'], 'uncertain')
        self.assertEqual(self.writes(scenario), [('legacy_create', {'num': 1})])
        self.assertEqual(self.store.setting('cultivationAttempt:' + self.accounts['dream'])['status'], 'uncertain')

    async def test_state_catalog_exposes_draw_only_for_dream_without_session_access(self):
        with patch.object(self.store, 'account', side_effect=AssertionError('state must not decrypt')):
            for provider in GAMES:
                response = await self.client.get('/api/state?provider=' + provider + '&view=compact')
                self.assertEqual(response.status, 200, await response.text())
                raw = await response.text()
                body = await response.json()
                actions = [row['action'] for row in body['tasks']]
                self.assertEqual('cultivation_draw' in actions, provider == 'dream')
                self.assertNotIn('OFFLINE_ONLY', raw)
                self.assertNotIn('draw-fixture.invalid', raw)
                self.assertEqual([row['id'] for row in body['accounts']], [self.accounts[provider]])
        self.assertEqual(self.factory.providers, [])

    async def test_jobs_http_route_normalizes_and_runs_real_task(self):
        scenario = self.scenario(fail='rare')
        options = {'drawCount': 11, 'stopOnRare': False, 'resolveOwnNewLowQuality': False}
        response = await self.post_job(options)
        self.assertEqual(response.status, 200, await response.text())
        job = (await response.json())['id']
        self.assertEqual((await self.finished(job))['state'], 'done')
        record = self.store.setting('cultivation:' + self.accounts['dream'])
        self.assertEqual(record['draws'], 11)
        # Every draw is rare in this scenario. Reaching 11 proves that the
        # HTTP option stopOnRare=False reaches the planner instead of defaulting.
        self.assertEqual(record['bestQuality'], 7)
        ledger = self.store.setting('legacyDrawLedger:' + self.accounts['dream'])
        self.assertEqual(ledger['progress']['target_draws'], legacy_draw_options(options)['drawCount'])
        self.assertEqual(len(self.writes(scenario)), 2)
        response = await self.client.get('/api/state?provider=dream&view=full')
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['cultivationRuns'][self.accounts['dream']]['draws'], 11)

    async def test_task_alias_routes_draw_and_provider_scope_rejects_foreign_accounts(self):
        scenario = self.scenario()
        response = await self.post_job({'drawCount': 1}, task_alias=True)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await self.finished((await response.json())['id']))['state'], 'done')
        before = self.store.rows('SELECT * FROM jobs')
        response = await self.post_job({'drawCount': 1}, account=self.accounts['cs'])
        self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), before)
        self.assertEqual(self.writes(scenario), [('legacy_create', {'num': 1})])

    async def test_http_rejects_unsupported_providers_and_invalid_options_before_dispatch(self):
        with patch.object(self.store, 'account', side_effect=AssertionError('reject before decryption')):
            for provider in ('cs', 'wushuang', 'dianfeng'):
                response = await self.post_job({'drawCount': 1}, provider=provider)
                self.assertEqual(response.status, 400, await response.text())
            for options in ({'drawCount': True}, {'drawCount': 0}, {'maxDiamondSpeedup': -1},
                            {'allowExchangeExp': 1}, {'command': 'legacy_create'}):
                with self.subTest(options=options):
                    response = await self.post_job(options)
                    self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.factory.providers, [])


if __name__ == '__main__':
    unittest.main()
