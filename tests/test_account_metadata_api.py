"""Account display edits with a real temporary Store and loopback HTTP only."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aiohttp.test_utils import TestClient, TestServer

from app import make_app
from storage import ACCOUNT_METADATA_PREFIX, Store


TOKEN = 'OFFLINE-METADATA-TOKEN-NEVER-RETURN'
AUTH = 'OFFLINE-METADATA-AUTH-NEVER-RETURN'


class NoGameRunner:
    """This API suite never creates a task or reaches a game transport."""
    def __init__(self, store, *, session_hub):
        self.store = store

    async def scheduler(self):
        await asyncio.Event().wait()

    async def close(self):
        pass


class AccountMetadataApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = ROOT.parent.parent if ROOT.parent.name == 'outputs' else ROOT
        (workspace / 'work').mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='metadata-api-', dir=workspace / 'work')
        self.store = Store(self.temp.name)
        self.account = self.store.save_account('原备注', '创世', '原分组',
            {'url': 'ws://offline.invalid/agent', 'roleToken': TOKEN,
             'auth': {'fixtureSign': AUTH}, 'serverId': 1}, 'offline-fingerprint')
        self.store.mark_account(self.account, 'verified', {'roleId': '101', 'name': '离线角色', 'serverId': 1})
        self.other = self.store.save_account('另一个账号', '无双', '另一组',
            {'url': 'ws://offline.invalid/agent', 'roleToken': 'OTHER-OFFLINE-TOKEN'}, 'other-fingerprint')
        self.follow = {'accountId': self.account, 'ownRoleId': '101', 'legionId': '10',
                       'leaderRoleId': '901', 'leaderName': '副团长', 'speed': True}
        self.store.set_setting('follow:' + self.account, self.follow)
        self.hosts = set()
        self.app = make_app(self.temp.name, {'127.0.0.1'}, self.hosts, store=self.store,
                            runner_factory=NoGameRunner, session_hub=SimpleNamespace(cs_login=object()))
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.host = self.client.server.host + ':' + str(self.client.server.port)
        self.hosts.add(self.host)

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    def snapshot(self):
        return {table: self.store.rows('SELECT * FROM ' + table + ' ORDER BY rowid')
                for table in ('accounts', 'jobs', 'items', 'settings', 'events')}

    async def patch(self, payload, *, account=None, headers=None):
        return await self.client.patch('/api/accounts/' + (account or self.account),
                                       json=payload, headers=headers)

    async def test_valid_patch_changes_only_display_columns_and_returns_public_account(self):
        original = self.snapshot()
        response = await self.patch({'label': '  盐场二队03  ', 'group': '  小号组  '},
                                    headers={'Origin': 'http://' + self.host})
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(set(body), {'account'})
        self.assertEqual(set(body['account']),
                         {'id', 'label', 'game', 'group_name', 'state', 'summary', 'checked_at'})
        self.assertEqual(body['account']['id'], self.account)
        self.assertEqual((body['account']['label'], body['account']['group_name']), ('盐场二队03', '小号组'))
        before = next(row for row in original['accounts'] if row['id'] == self.account)
        after = self.store.rows('SELECT * FROM accounts WHERE id=?', (self.account,))[0]
        self.assertEqual({k: v for k, v in before.items() if k not in ('label', 'group_name')},
                         {k: v for k, v in after.items() if k not in ('label', 'group_name')})
        self.assertEqual(self.store.setting('follow:' + self.account), self.follow)
        self.assertIs(self.store.setting(ACCOUNT_METADATA_PREFIX + self.account), True)
        self.assertEqual(self.store.rows('SELECT * FROM accounts WHERE id=?', (self.other,))[0],
                         next(row for row in original['accounts'] if row['id'] == self.other))
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    async def test_batch_group_is_scoped_and_never_reads_credentials(self):
        extra = self.store.save_account('创世二号', '创世', '原分组',
            {'url': 'ws://offline.invalid/agent', 'roleToken': TOKEN}, 'group-extra')
        before = self.snapshot()
        with patch('storage.protect', side_effect=AssertionError('Grouping must not open a game session')):
            response = await self.client.post('/api/accounts/group?provider=cs',
                json={'accountIds': [self.account, extra], 'group': '  日常组  '})
        value = await response.json()
        self.assertEqual(response.status, 200, value)
        self.assertEqual({row['id'] for row in value['accounts']}, {self.account, extra})
        self.assertTrue(all(row['group_name'] == '日常组' and isinstance(row['summary'], dict) for row in value['accounts']))
        for row in value['accounts']:
            self.assertNotIn('secret', row)
            self.assertNotIn('credentials', row)
            self.assertIs(self.store.setting(ACCOUNT_METADATA_PREFIX + row['id']), True)
        for original in before['accounts']:
            current = self.store.rows('SELECT * FROM accounts WHERE id=?', (original['id'],))[0]
            self.assertEqual({k:v for k,v in current.items() if k != 'group_name'},
                             {k:v for k,v in original.items() if k != 'group_name'})
        self.assertEqual(self.store.rows('SELECT group_name FROM accounts WHERE id=?', (self.other,))[0]['group_name'], '另一组')

    async def test_add_empty_group_persists_without_moving_accounts(self):
        before=self.store.accounts()
        for name in ('  盐场一队  ','盐场一队'):
            response=await self.client.post('/api/account-groups?provider=cs',json={'name':name})
            self.assertEqual(response.status,200,await response.text())
            groups=(await response.json())['groups']
            self.assertEqual(groups.count('盐场一队'),1)
        self.assertEqual(self.store.accounts(),before)
        self.assertIn('盐场一队',self.store.setting('accountGroups:cs'))
        self.assertIsNone(self.store.setting('accountGroups:dream'))
        value=await (await self.client.get('/api/state?provider=cs&view=compact')).json()
        self.assertIn('默认分组',value['accountGroups'])
        self.assertIn('盐场一队',value['accountGroups'])

    async def test_group_creation_requires_provider_and_valid_name(self):
        for url,payload in [('/api/account-groups',{'name':'新组'}),
                            ('/api/account-groups?provider=cs',{'name':' '}),
                            ('/api/account-groups?provider=cs',{'name':'a\nb'})]:
            response=await self.client.post(url,json=payload)
            self.assertEqual(response.status,400,await response.text())

    async def test_batch_group_rejects_foreign_or_invalid_selection_without_partial_changes(self):
        before = self.snapshot()
        for payload in ({'accountIds': [self.account, self.other], 'group': '新组'},
                        {'accountIds': [self.account, 'missing'], 'group': '新组'},
                        {'accountIds': [self.account, self.account], 'group': '新组'},
                        {'accountIds': [], 'group': '新组'},
                        {'accountIds': [self.account], 'group': ' '},
                        {'accountIds': [self.account], 'group': 'x\n'},
                        {'accountIds': [self.account], 'group': '新组', 'label': '伪造'}):
            response = await self.client.post('/api/accounts/group?provider=cs', json=payload)
            self.assertEqual(response.status, 400, await response.text())
            self.assertEqual(self.snapshot(), before)

    async def test_batch_group_transaction_rolls_back_if_metadata_marker_cannot_be_saved(self):
        before = self.snapshot()
        self.store.db.execute("CREATE TRIGGER refuse_group_marker BEFORE INSERT ON settings "
                              "WHEN NEW.key LIKE 'accountMetadata:%' "
                              "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        response = await self.client.post('/api/accounts/group?provider=cs',
            json={'accountIds': [self.account], 'group': '不应保存'})
        self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(self.snapshot(), before)

    async def test_running_account_edit_does_not_modify_job_items_follow_or_identity(self):
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('fixture-job','salt_follow','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state,step,note) VALUES('fixture-job',?,'running','跟随','离线测试')", (self.account,))
        self.assertTrue(self.store.busy(self.account))
        original = self.snapshot()
        response = await self.patch({'label': '忙碌时新备注', 'group': '运行中分组'})
        self.assertEqual(response.status, 200, await response.json())
        current = self.snapshot()
        self.assertEqual(current['jobs'], original['jobs'])
        self.assertEqual(current['items'], original['items'])
        self.assertEqual(self.store.setting('follow:' + self.account), self.follow)
        self.assertTrue(self.store.busy(self.account))
        self.assertEqual(self.store.account(self.account)['summary']['roleId'], '101')
        self.assertEqual(self.store.account(self.account)['credentials']['roleToken'], TOKEN)

    async def test_unknown_missing_fields_and_non_objects_are_rejected_without_changes(self):
        valid = {'label': '新备注', 'group': '新组'}
        invalid = [[], 'text', 1, True, {}, {'label': '新备注'}, {'group': '新组'}]
        invalid.extend({**valid, key: value} for key, value in (
            ('id', self.other), ('game', '梦想'), ('state', 'failed'), ('summary', {'roleId': '999'}),
            ('credentials', {'roleToken': 'forged'}), ('password', 'forged'), ('group_name', '别名字段')))
        original = self.snapshot()
        for payload in invalid:
            with self.subTest(payload=payload):
                response = await self.patch(payload)
                self.assertEqual(response.status, 400, await response.text())
                self.assertEqual(self.snapshot(), original)

    async def test_invalid_types_empty_overlong_and_invisible_text_leave_state_unchanged(self):
        original = self.snapshot()
        invalid = [None, False, 1, [], {}, '', '   ', 'line\nbreak', '\ttext',
                   'invisible\u200btext', 'line\u2028separator']
        for field in ('label', 'group'):
            for value in invalid + ['长' * (81 if field == 'label' else 51)]:
                payload = {'label': '新备注', 'group': '新组', field: value}
                with self.subTest(field=field, value=value):
                    response = await self.patch(payload)
                    self.assertEqual(response.status, 400, await response.text())
                    self.assertEqual(self.snapshot(), original)

    async def test_missing_account_returns_controlled_error_and_changes_nothing(self):
        original = self.snapshot()
        response = await self.patch({'label': '新备注', 'group': '新组'}, account='does-not-exist')
        self.assertEqual(response.status, 400)
        self.assertEqual(await response.json(), {'error': '账号不存在'})
        self.assertEqual(self.snapshot(), original)

    async def test_cross_origin_cross_site_bad_host_and_bad_content_type_cannot_edit(self):
        original = self.snapshot()
        for headers in ({'Origin': 'https://external.invalid'},
                        {'Origin': 'http://' + self.host, 'Sec-Fetch-Site': 'cross-site'},
                        {'Host': 'external.invalid'}):
            with self.subTest(headers=headers):
                response = await self.patch({'label': '新备注', 'group': '新组'}, headers=headers)
                self.assertEqual(response.status, 403)
                self.assertEqual(self.snapshot(), original)
        response = await self.client.patch('/api/accounts/' + self.account,
            data=json.dumps({'label': '新备注', 'group': '新组'}), headers={'Content-Type': 'text/plain'})
        self.assertEqual(response.status, 415)
        self.assertEqual(self.snapshot(), original)

    async def test_response_and_following_state_never_return_credentials_or_fingerprint(self):
        response = await self.patch({'label': '普通备注', 'group': '普通分组'})
        raw = await response.text()
        for forbidden in (TOKEN, AUTH, 'credentials', 'roleToken', 'fingerprint', 'secret'):
            self.assertNotIn(forbidden, raw)
        for endpoint in ('/api/state', '/api/health'):
            response = await self.client.get(endpoint)
            self.assertEqual(response.status, 200)
            raw = await response.text()
            for secret in (TOKEN, AUTH, 'OTHER-OFFLINE-TOKEN', 'offline-fingerprint'):
                self.assertNotIn(secret, raw)

    async def test_html_like_remark_is_stored_as_exact_text_and_editor_module_is_served(self):
        label = '<img src=x onerror=alert(1)>'
        response = await self.patch({'label': label, 'group': '<b>普通组</b>'})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['account']['label'], label)
        self.assertEqual(self.store.account(self.account)['label'], label)
        response = await self.client.get('/static/account-editor.js')
        self.assertEqual(response.status, 200)
        self.assertIn('javascript', response.headers['Content-Type'])
        self.assertIn('createAccountEditor', await response.text())


if __name__ == '__main__':
    unittest.main()
