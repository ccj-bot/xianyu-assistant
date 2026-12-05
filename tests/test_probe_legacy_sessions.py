"""Legacy stored sessions through the real Runner, without external sockets."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from game_client import GameError
from jobs import Runner
from session_hub import SessionHub, account_session
from storage import Store


class LegacyBindingTest(unittest.TestCase):
    def test_only_saved_cs_identity_restores_null_server_without_mutating_credentials(self):
        original = {'serverId': None, 'auth': {'id': 'fixture-user'}}
        before = deepcopy(original)
        result = account_session(original, {'serverId': 7, 'roleId': '42'})
        self.assertEqual((result['serverId'], result['expectedRoleId']), (7, 42))
        self.assertEqual(original, before)
        for update in ({'sessionProvider': 'wushuang'}, {'sessionProvider': 'dream'}, {'serverId': 8}):
            credentials = {**original, **update}
            self.assertEqual(account_session(credentials, {'serverId': 7, 'roleId': '42'}), credentials)

    def test_missing_identity_is_not_guessed_and_conflicting_role_is_rejected(self):
        credentials = {'serverId': None}
        self.assertEqual(account_session(credentials, {'roleId': '42'}), credentials)
        for saved in ({'roleId': True, 'serverId': 7}, {'roleId': '42', 'serverId': 0}):
            with self.subTest(saved=saved), self.assertRaises(GameError):
                account_session(credentials, saved)
        with self.assertRaises(GameError):
            account_session({'serverId': None, 'expectedRoleId': 43}, {'roleId': '42', 'serverId': 7})


class LegacyProbeQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.observed = []
        self.actual_role = 42
        owner = self

        class Adapter:
            async def refresh(self, credentials):
                owner.observed.append(('refresh', credentials['serverId'], credentials['expectedRoleId']))
                return {**credentials, 'roleToken': 'refreshed-fixture-token'}

        class Client:
            def __init__(self, credentials):
                owner.observed.append(('client', credentials['serverId'], credentials['expectedRoleId']))
            async def __aenter__(self): return self
            async def __aexit__(self, *_): pass
            async def request(self, command, params):
                owner.observed.append(('request', command))
                return {'role': {'roleId': owner.actual_role, 'serverId': 7, 'name': 'fixture'}}

        self.runner = Runner(self.store, session_hub=SessionHub(cs_login=Adapter(), game_client_factory=Client))
        credentials = {'url': 'ws://game-fixture.example/agent', 'roleToken': 'fixture-token',
                       'serverId': None, 'version': '2.50.3-native', 'deviceId': 'fixture-device',
                       'auth': {'id': 'fixture-user', 'sign': 'fixture-sign'}}
        self.account = self.store.save_account('legacy', '创世', 'fixture', credentials, 'legacy-fixture')
        self.store.mark_account(self.account, 'failed', {'roleId': '42', 'serverId': 7, 'sessionProvider': 'cs'})

    async def asyncTearDown(self):
        await self.runner.close()
        self.store.db.close()
        self.temp.cleanup()

    async def probe(self):
        job = self.runner.create('probe', [self.account])
        await self.runner.tasks[job]
        return self.store.rows('SELECT state FROM items WHERE job_id=?', (job,))[0]['state']

    async def test_failed_legacy_account_recovers_through_normal_probe(self):
        self.assertEqual(await self.probe(), 'done')
        self.assertEqual(self.store.account(self.account)['state'], 'verified')
        self.assertIn(('refresh', 7, 42), self.observed)
        self.assertIn(('client', 7, 42), self.observed)
        self.assertEqual([row for row in self.observed if row[0]=='request'], [('request', 'role_getroleinfo')])

    async def test_changed_ws_role_remains_failed_and_no_game_action_runs(self):
        self.actual_role = 43
        self.assertEqual(await self.probe(), 'failed')
        self.assertEqual(self.store.account(self.account)['state'], 'failed')
        self.assertEqual([row for row in self.observed if row[0]=='request'], [('request', 'role_getroleinfo')])


if __name__ == '__main__':
    unittest.main()
