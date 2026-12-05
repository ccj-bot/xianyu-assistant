"""Verified-role deduplication fixtures. No network or real game credentials."""
import asyncio
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import Store, account_origin
import jobs
from jobs import Runner


def credentials(provider='dream', server=27001, token='opaque-fixture-one', url='ws://fixture.invalid/agent'):
    result = {'sessionProvider': provider, 'url': url, 'roleToken': token,
              'auth': {'authTicket': 'fixture-refresh-ticket', 'account': 'fixture-account'}}
    if server is not None:
        result['serverId'] = server
    return result


def summary(server=27001, role='42'):
    result = {'roleId': role, 'name': 'fixture-role', 'level': 1}
    if server is not None:
        result['serverId'] = server
    return result


class AccountIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def save(self, creds=None, observed=None, game='梦想', label='fixture'):
        return self.store.save_verified_account(label, game, 'fixture-group',
                                               credentials() if creds is None else creds,
                                               summary() if observed is None else observed)

    def legacy(self, creds=None, observed=None, *, fingerprint='legacy-one'):
        account = self.store.save_account('legacy', '梦想', 'old-group',
                    credentials() if creds is None else creds, fingerprint)
        self.store.mark_account(account, 'needs_login', summary() if observed is None else observed)
        return account

    def history(self, account, state='done'):
        self.store.execute('INSERT INTO jobs(id,action,state,created_at) VALUES(?,?,?,?)',
                           ('old-job', 'probe', state, 'fixture-time'))
        self.store.execute('INSERT INTO items(job_id,account_id,state,note) VALUES(?,?,?,?)',
                           ('old-job', account, state, 'keep-this-history'))
        self.store.log('old-job', account, 'keep-this-event')
        self.store.set_setting('follow:' + account, {'leaderRoleId': '999', 'speed': True})
        self.store.set_setting('club:' + account, {'legionId': 88})

    def test_rotating_opaque_tokens_reuse_each_provider_role(self):
        for provider, game in [('cs', '创世'), ('wushuang', '无双'), ('dream', '梦想')]:
            with self.subTest(provider=provider):
                first = self.save(credentials(provider), game=game)
                before = self.store.db.execute('SELECT fingerprint FROM accounts WHERE id=?', (first,)).fetchone()[0]
                updated = credentials(provider, token='opaque-fixture-two')
                updated['auth']['authTicket'] = 'new-fixture-ticket'
                second = self.save(updated, game=game, label='updated-label')
                self.assertEqual(first, second)
                row = self.store.account(second)
                self.assertEqual(row['credentials']['roleToken'], 'opaque-fixture-two')
                self.assertEqual(row['credentials']['auth']['authTicket'], 'new-fixture-ticket')
                self.assertEqual(row['state'], 'verified')
                self.assertEqual(row['label'], 'updated-label')
                self.assertEqual(row['fingerprint'], before)
        self.assertEqual(len(self.store.accounts()), 3)

    def test_legacy_relogin_keeps_id_history_events_and_follow_settings(self):
        account = self.legacy()
        self.history(account)
        jobs_before = self.store.rows('SELECT * FROM jobs')
        items_before = self.store.rows('SELECT * FROM items')
        events_before = self.store.rows('SELECT * FROM events')
        updated = self.save(credentials(token='rotated-opaque-fixture'))
        self.assertEqual(updated, account)
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), jobs_before)
        self.assertEqual(self.store.rows('SELECT * FROM items'), items_before)
        self.assertEqual(self.store.rows('SELECT * FROM events'), events_before)
        self.assertEqual(self.store.setting('follow:' + account), {'leaderRoleId': '999', 'speed': True})
        self.assertEqual(self.store.setting('club:' + account), {'legionId': 88})
        self.assertTrue(self.store.account(account)['fingerprint'].startswith('verified:'))
        self.assertEqual(len(self.store.accounts()), 1)

    def test_busy_same_identity_cannot_replace_session(self):
        for state in ('queued', 'running', 'paused'):
            with self.subTest(state=state):
                self.store.execute('DELETE FROM items')
                self.store.execute('DELETE FROM jobs')
                self.store.execute('DELETE FROM accounts')
                account = self.legacy()
                self.history(account, state)
                before = self.store.account(account)
                with self.assertRaisesRegex(ValueError, '任务'):
                    self.save(credentials(token='must-not-replace'))
                self.assertEqual(self.store.account(account), before)
                self.assertEqual(self.store.rows('SELECT state FROM jobs')[0]['state'], state)
                self.assertEqual(self.store.rows('SELECT note FROM items')[0]['note'], 'keep-this-history')

    def test_multiple_legacy_aliases_are_not_merged_or_deleted(self):
        first = self.legacy(fingerprint='legacy-one')
        second = self.legacy(credentials(token='other-token'), fingerprint='legacy-two')
        self.history(first)
        before = self.store.rows('SELECT * FROM accounts ORDER BY id')
        with self.assertRaisesRegex(ValueError, '多个接入记录'):
            self.save()
        self.assertEqual(self.store.rows('SELECT * FROM accounts ORDER BY id'), before)
        self.assertEqual(self.store.rows('SELECT account_id FROM items')[0]['account_id'], first)
        self.assertEqual({row['id'] for row in self.store.accounts()}, {first, second})

    def test_canonical_plus_legacy_alias_still_requires_explicit_resolution(self):
        canonical = self.save()
        alias = self.legacy(fingerprint='legacy-alias')
        with self.assertRaisesRegex(ValueError, '多个接入记录'):
            self.save(credentials(token='rotated'))
        self.assertEqual({row['id'] for row in self.store.accounts()}, {canonical, alias})

    def test_old_unknown_server_is_enriched_only_when_uniquely_matching(self):
        account = self.legacy(credentials(server=None), summary(server=None))
        self.assertEqual(self.save(), account)
        row = self.store.account(account)
        self.assertEqual(row['summary']['serverId'], 27001)
        self.assertEqual(row['credentials']['serverId'], 27001)

    def test_new_unknown_server_preserves_unique_previously_known_server(self):
        account = self.save()
        result = self.save(credentials(server=None, token='rotated'), summary(server=None))
        self.assertEqual(result, account)
        self.assertEqual(self.store.account(account)['summary']['serverId'], 27001)
        self.assertEqual(self.store.account(account)['credentials']['serverId'], 27001)

    def test_unknown_server_cannot_choose_between_two_known_internal_servers(self):
        first = self.save()
        second = self.save(credentials(server=27002), summary(server=27002))
        with self.assertRaisesRegex(ValueError, '多个接入记录'):
            self.save(credentials(server=None), summary(server=None))
        self.assertEqual({row['id'] for row in self.store.accounts()}, {first, second})

    def test_known_and_unknown_aliases_are_ambiguous_even_with_one_exact_match(self):
        self.save()
        self.legacy(credentials(server=None), summary(server=None), fingerprint='unknown-legacy')
        with self.assertRaisesRegex(ValueError, '多个接入记录'):
            self.save()

    def test_different_provider_origin_and_internal_server_remain_separate(self):
        variants = [
            ('梦想', credentials(), summary()),
            ('无双', credentials('wushuang'), summary()),
            ('创世', credentials('cs'), summary()),
            ('梦想', credentials(url='ws://other.invalid/agent'), summary()),
            ('梦想', credentials(url='wss://fixture.invalid/agent'), summary()),
            ('梦想', credentials(url='ws://fixture.invalid:81/agent'), summary()),
            ('梦想', credentials(server=27002), summary(server=27002)),
        ]
        ids = [self.save(creds, role, game=game) for game, creds, role in variants]
        self.assertEqual(len(set(ids)), len(variants))

    def test_default_ports_host_case_and_agent_path_do_not_duplicate_origin(self):
        first = self.save(credentials(url='ws://FIXTURE.invalid.:80/agent1'))
        second = self.save(credentials(url='ws://fixture.invalid/agent2', token='new-token'))
        self.assertEqual(first, second)
        self.assertEqual(account_origin('wss://FIXTURE.invalid:443/agent'), ('wss', 'fixture.invalid', 443))
        self.assertEqual(account_origin('ws://[2001:db8::1]:80/agent'),
                         account_origin('ws://[2001:0DB8:0:0::1]/agent'))

    def test_observed_server_and_requested_server_conflict_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '区服不一致'):
            self.save(credentials(server=27001), summary(server=27002))
        self.assertEqual(self.store.accounts(), [])

    def test_observed_actual_server_can_fill_missing_session_server(self):
        account = self.save(credentials(server=None), summary(server=27001))
        row = self.store.account(account)
        self.assertEqual(row['credentials']['serverId'], 27001)
        self.assertEqual(row['summary']['serverId'], 27001)

    def test_invalid_roles_servers_and_provider_conflicts_write_nothing(self):
        invalid = [None, '', True, False, 0, -1, 1.2, 'bad', '１２', str(2 ** 63)]
        for value in invalid:
            with self.subTest(role=value):
                with self.assertRaises(ValueError):
                    self.save(observed=summary(role=value))
        for value in (0, -1, True, 'bad'):
            with self.subTest(server=value):
                with self.assertRaises(ValueError):
                    self.save(credentials(server=value), summary(server=None))
        with self.assertRaises(ValueError):
            self.save(credentials('cs'), game='梦想')
        with self.assertRaises(ValueError):
            self.save(observed={**summary(), 'sessionProvider': 'cs'})
        self.assertEqual(self.store.accounts(), [])

    def test_invalid_origins_are_rejected_before_writing(self):
        for url in ('http://fixture.invalid/agent', 'ws://fixture.invalid:0/agent',
                    'ws://fixture.invalid:65536/agent', 'ws://user:pass@fixture.invalid/agent',
                    'ws://fixture.invalid /agent', 'ws:///agent'):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    self.save(credentials(url=url))
        self.assertEqual(self.store.accounts(), [])

    def test_password_fields_are_never_saved_even_if_nested(self):
        for location in ('top', 'auth', 'nested', 'summary'):
            with self.subTest(location=location):
                creds = credentials()
                role = summary()
                if location == 'top':
                    creds['password'] = 'fixture-raw-password'
                elif location == 'auth':
                    creds['auth']['Password'] = 'fixture-raw-password'
                elif location == 'nested':
                    creds['extra'] = [{'pwd': 'fixture-raw-password'}]
                else:
                    role['passwd'] = 'fixture-raw-password'
                with self.assertRaisesRegex(ValueError, '原始密码'):
                    self.save(creds, role)
        self.assertEqual(self.store.accounts(), [])

    def test_inputs_are_not_modified_and_leading_zero_ids_are_canonical(self):
        creds = credentials(server='027001')
        role = summary(server='27001', role='00042')
        before = copy.deepcopy((creds, role))
        account = self.save(creds, role)
        self.assertEqual((creds, role), before)
        self.assertEqual(self.save(), account)
        self.assertEqual(self.store.account(account)['summary']['roleId'], '42')


class FastPacing:
    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        await asyncio.sleep(min(delay, .001))


class RunnerIdentityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.calls = []
        self.connected = []
        self.closed = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.first_read = asyncio.Event()
        test = self

        class FakeClient:
            def __init__(self, creds):
                self.creds = creds
                self.label = creds['fixtureAccount']

            async def __aenter__(self):
                test.connected.append(self.label)
                return self

            async def __aexit__(self, *_):
                test.closed.append(self.label)

            async def request(self, command, params):
                test.calls.append((self.label, command, copy.deepcopy(params)))
                if command == 'role_getroleinfo':
                    test.first_read.set()
                    await test.gate.wait()
                    role = {'roleId': 42, 'name': self.label}
                    if self.creds.get('serverId') is not None:
                        role['serverId'] = self.creds['serverId']
                    return {'role': role}
                return {}

        async def fake_refresh(creds):
            return dict(creds)

        self.runner = Runner(self.store, client_factory=FakeClient, daily_factory=FakeClient,
                             refresh=fake_refresh)
        self.pacing = patch.object(jobs, 'asyncio', FastPacing())
        self.pacing.start()

    async def asyncTearDown(self):
        try:
            self.gate.set()
            await self.runner.close()
        finally:
            self.pacing.stop()
            self.store.db.close()
            self.tmp.cleanup()

    def account(self, label, *, provider='dream', server=27001, url='ws://fixture.invalid/agent'):
        game = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想'}[provider]
        creds = credentials(provider, server, token='opaque-fixture-' + label, url=url)
        creds['fixtureAccount'] = label
        # Provisional imports deliberately permit historical aliases. The
        # runner must reject their shared verified identity at queue admission.
        account = self.store.save_account(label, game, 'fixture-group', creds, 'legacy:' + label)
        self.store.mark_account(account, 'verified', summary(server=server))
        return account

    async def test_duplicate_role_selection_never_creates_a_job_or_connection(self):
        for unknown_server in (False, True):
            with self.subTest(unknown_server=unknown_server):
                suffix = 'unknown' if unknown_server else 'known'
                first = self.account('first-' + suffix, server=None if unknown_server else 27001,
                                     url='ws://' + suffix + '.invalid/agent')
                alias = self.account('alias-' + suffix, server=27001,
                                     url='ws://' + suffix.upper() + '.invalid:80/agent2')
                with self.assertRaisesRegex(ValueError, '同一角色'):
                    self.runner.create('daily', [first, alias])
                self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
                self.assertEqual(self.store.rows('SELECT * FROM items'), [])
                self.assertEqual(self.runner.tasks, {})
                self.assertEqual(self.connected, [])
                self.assertEqual(self.calls, [])

    async def test_an_alias_cannot_queue_while_the_role_is_queued_running_or_paused(self):
        first = self.account('active')
        alias = self.account('alias', url='ws://FIXTURE.invalid:80/agent2')
        self.gate.clear()
        job = self.runner.create('daily', [first])
        task = self.runner.tasks[job]
        with self.assertRaisesRegex(ValueError, '另一条账号记录'):
            self.runner.create('daily', [alias])
        await asyncio.wait_for(self.first_read.wait(), 2)
        self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?', (job,))[0]['state'], 'running')
        with self.assertRaisesRegex(ValueError, '另一条账号记录'):
            self.runner.create('daily', [alias])
        self.runner.control(job, 'pause')
        with self.assertRaisesRegex(ValueError, '另一条账号记录'):
            self.runner.create('daily', [alias])
        self.assertEqual(len(self.store.rows('SELECT * FROM jobs')), 1)
        self.assertEqual(self.connected, ['active'])
        self.runner.control(job, 'stop')
        self.gate.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.store.rows('SELECT state FROM items WHERE account_id=?', (first,))[0]['state'], 'stopped')
        self.assertEqual([command for _, command, _ in self.calls], ['role_getroleinfo'])
        self.assertEqual(self.closed, ['active'])

    async def test_same_role_id_in_other_provider_origin_or_internal_server_can_run_independently(self):
        variants = [
            ('cs', 'cs', 27001, 'ws://fixture.invalid/agent'),
            ('ws', 'wushuang', 27001, 'ws://fixture.invalid/agent'),
            ('dream', 'dream', 27001, 'ws://fixture.invalid/agent'),
            ('other-origin', 'dream', 27001, 'ws://other.invalid/agent'),
            ('other-server', 'dream', 27002, 'ws://fixture.invalid/agent'),
        ]
        ids = [self.account(label, provider=provider, server=server, url=url)
               for label, provider, server, url in variants]
        for action in ('probe', 'daily'):
            with self.subTest(action=action):
                self.calls.clear()
                self.connected.clear()
                self.closed.clear()
                job = self.runner.create(action, ids)
                task = self.runner.tasks[job]
                await asyncio.wait_for(task, 30)
                self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?', (job,))[0]['state'], 'done')
                items = self.store.rows('SELECT account_id,state FROM items WHERE job_id=?', (job,))
                self.assertEqual({item['account_id'] for item in items}, set(ids))
                self.assertEqual({item['state'] for item in items}, {'done'})
                self.assertCountEqual(self.connected, [row[0] for row in variants])
                self.assertCountEqual(self.closed, [row[0] for row in variants])
                for account_id, (label, provider, server, _) in zip(ids, variants):
                    observed = self.store.account(account_id)['summary']
                    self.assertEqual((observed['sessionProvider'], observed['serverId'], observed['roleId']),
                                     (provider, server, '42'))
                    commands = [command for name, command, _ in self.calls if name == label]
                    if action == 'probe':
                        self.assertEqual(commands, ['role_getroleinfo'])
                    else:
                        self.assertEqual(commands[0], 'role_getroleinfo')
                        self.assertEqual(commands[-1], 'role_getroleinfo')
                        self.assertGreaterEqual(len(commands), 5)
                        self.assertIn('system_claimhangupreward', commands)


if __name__ == '__main__':
    unittest.main(verbosity=2)
