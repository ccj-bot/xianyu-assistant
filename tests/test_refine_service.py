"""Real temporary SQLite + parser fixtures; saving targets never opens a game."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from assets_task import inspect_assets
from game_client import role_summary
from refine_service import refine_states, save_refine_rule
from storage import Store


NOW = 1_800_000_000
TOKEN = 'REFINE-SERVICE-OFFLINE-TOKEN-NEVER-RETURN'
AUTH = 'REFINE-SERVICE-OFFLINE-AUTH-NEVER-RETURN'
GAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想'}


def temporary_workspace(prefix):
    workspace = ROOT.parent.parent if ROOT.parent.name == 'outputs' else ROOT
    (workspace / 'work').mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=workspace / 'work')


def fixture_policy(**changes):
    return {'heroId': '101', 'part': 1,
            'targets': [{'attrId': 103, 'minColor': 6, 'count': 1}],
            'maxAttempts': 100, 'materialBudget': 5000, **changes}


def fixture_assets(provider='cs', role_id='42', server_id=1, equip_id=5001):
    word = {'colorId': 6, 'attrId': 103, 'attrNum': 80,
            'allAttrNum': 80000, 'isLocked': True}
    equip = {'equipId': equip_id, 'level': 4000, 'curQuenchId': 0,
             'quenchTimes': 100, 'quenchTimes2': 0, 'seed': 987654321,
             'quenches': {'1': word}, 'quenches2': {}}
    snapshot = {'role': {'roleId': int(role_id), 'serverId': server_id, 'name': '离线角色',
        'heroes': {'101': {'heroId': 101, 'artifactId': 0, 'pearlId': 0,
                          'equipment': {'1': equip, '2': dict(equip, equipId=5002)}}},
        'items': {'1022': {'itemId': 1022, 'quantity': 3000}},
        'expireItems': {}, 'pack': {}, 'artifactBooks': {}, 'artifactBook': {}, 'pearlMap': {}}}
    credentials = {'sessionProvider': provider, 'serverId': server_id,
                   'url': 'ws://offline.invalid/agent', 'roleToken': TOKEN,
                   'auth': {'fixtureSign': AUTH}}
    summary = role_summary(snapshot, credentials)
    with patch('assets_task.time.time', return_value=NOW):
        assets = inspect_assets(snapshot, provider=provider, summary=summary, reference={})
    return assets, summary, credentials


def add_fixture_account(store, *, provider='cs', role_id='42', server_id=1, read=True):
    assets, summary, credentials = fixture_assets(provider, role_id, server_id)
    account_id = store.save_account('离线' + provider + role_id, GAMES[provider], '测试组',
                                    credentials, 'fixture-' + provider + role_id)
    store.mark_account(account_id, 'verified', summary)
    if read:
        store.set_setting('assets:' + account_id, assets)
    return account_id


def db_snapshot(store):
    return {name: store.rows('SELECT * FROM ' + name + ' ORDER BY rowid')
            for name in ('accounts', 'jobs', 'items', 'settings', 'events')}


class RefineServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = temporary_workspace('refine-service-')
        self.store = Store(self.temp.name)
        self.account = add_fixture_account(self.store)
        self.other = add_fixture_account(self.store, provider='wushuang', role_id='84')
        self.follow = {'accountId': self.account, 'ownRoleId': '42', 'legionId': '10',
                       'leaderRoleId': '901', 'leaderName': '离线副团长', 'speed': True}
        self.store.set_setting('follow:' + self.account, self.follow)
        self.clock = patch('refine_service.time.time', return_value=NOW)
        self.clock.start()

    def tearDown(self):
        self.clock.stop()
        self.store.db.close()
        self.temp.cleanup()

    def assets(self, account=None, **changes):
        account = account or self.account
        value = self.store.setting('assets:' + account)
        value.update(changes)
        self.store.set_setting('assets:' + account, value)
        return value

    def save(self, policy=None, account=None):
        return save_refine_rule(self.store, account or self.account,
                                fixture_policy() if policy is None else policy)

    def preview(self):
        return refine_states(self.store, self.account)['previews']['101:1']

    def assert_refused_without_mutation(self, *, policy=None, account=None):
        before = db_snapshot(self.store)
        with self.assertRaises(ValueError):
            self.save(policy, account)
        self.assertEqual(db_snapshot(self.store), before)

    def test_saved_target_binds_account_own_role_provider_server_and_equipment(self):
        raw = fixture_policy()
        result = self.save(raw)
        self.assertEqual((result['ownRoleId'], result['provider'], result['serverId']), ('42', 'cs', 1))
        rule = result['rules']['101:1']
        self.assertEqual(rule['equipId'], 5001)
        self.assertEqual(rule['savedAt'], NOW)
        self.assertEqual(rule['policy'], dict(raw, preserveLocks=True))
        self.assertEqual(self.store.setting('refineRules:' + self.account)['rules']['101:1'], rule)
        raw['targets'][0]['count'] = 5
        self.assertEqual(self.store.setting('refineRules:' + self.account)['rules']['101:1']['policy']['targets'][0]['count'], 1)

    def test_saving_busy_account_does_not_decrypt_connect_modify_accounts_jobs_follow_or_assets(self):
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('offline-job','salt_follow','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state,step,note) VALUES('offline-job',?,'running','跟随','离线')", (self.account,))
        before = db_snapshot(self.store)
        with (patch.object(self.store, 'account', side_effect=AssertionError('No credentials may be decrypted')),
              patch('aiohttp.ClientSession', side_effect=AssertionError('No network session'))):
            self.save()
        after = db_snapshot(self.store)
        for table in ('accounts', 'jobs', 'items'):
            self.assertEqual(after[table], before[table])
        before_settings = {r['key']: r['value'] for r in before['settings']}
        after_settings = {r['key']: r['value'] for r in after['settings']}
        self.assertEqual({k: v for k, v in after_settings.items() if k != 'refineRules:' + self.account}, before_settings)
        self.assertTrue(self.store.busy(self.account))
        self.assertEqual(self.store.setting('follow:' + self.account), self.follow)

    def test_same_hero_and_part_on_two_accounts_have_independent_rules(self):
        first = self.save()
        second = self.save(fixture_policy(maxAttempts=25), self.other)
        self.assertEqual(first['ownRoleId'], '42')
        self.assertEqual(second['ownRoleId'], '84')
        self.assertEqual(second['provider'], 'wushuang')
        self.assertEqual(refine_states(self.store, self.account)['rules']['101:1']['policy']['maxAttempts'], 100)
        self.assertEqual(refine_states(self.store, self.other)['rules']['101:1']['policy']['maxAttempts'], 25)

    def test_updates_preserve_other_equipment_rules_and_normalized_policy_round_trips(self):
        first = self.save()
        self.save(fixture_policy(part=2, maxAttempts=20))
        self.save(first['rules']['101:1']['policy'])
        result = self.save(fixture_policy(maxAttempts=50))
        self.assertEqual(set(result['rules']), {'101:1', '101:2'})
        self.assertEqual(result['rules']['101:2']['policy']['maxAttempts'], 20)
        self.assertEqual(result['rules']['101:1']['policy']['maxAttempts'], 50)

    def test_no_saved_setting_has_empty_rules_and_previews(self):
        self.assertEqual(refine_states(self.store, self.account), {'rules': {}, 'previews': {}})

    def test_missing_unverified_account_and_never_read_assets_are_refused(self):
        self.assert_refused_without_mutation(account='does-not-exist')
        self.store.mark_account(self.account, 'awaiting')
        self.assert_refused_without_mutation()
        self.store.mark_account(self.account, 'verified')
        self.store.execute('DELETE FROM settings WHERE key=?', ('assets:' + self.account,))
        self.assert_refused_without_mutation()

    def test_unknown_hero_part_missing_or_ambiguous_equipment_are_refused(self):
        self.assert_refused_without_mutation(policy=fixture_policy(heroId='999'))
        self.assert_refused_without_mutation(policy=fixture_policy(part=4))
        original = self.store.setting('assets:' + self.account)
        for equip_id in (None, 0, True, '5001'):
            value = deepcopy(original)
            value['refining']['rows'][0]['equipId'] = equip_id
            self.store.set_setting('assets:' + self.account, value)
            with self.subTest(equip_id=equip_id):
                self.assert_refused_without_mutation()
        value = deepcopy(original)
        value['refining']['rows'].append(deepcopy(value['refining']['rows'][0]))
        self.store.set_setting('assets:' + self.account, value)
        self.assert_refused_without_mutation()

    def test_first_save_rejects_cross_role_provider_and_server_assets_without_mutation(self):
        original = self.store.setting('assets:' + self.account)
        for field in ('role', 'provider', 'server', 'sessionProvider'):
            value = deepcopy(original)
            if field == 'role':
                value['role']['roleId'] = '84'
            elif field == 'provider':
                value['provider'] = 'wushuang'
            elif field == 'server':
                value['role']['serverId'] = 2
            else:
                value['role']['sessionProvider'] = 'dream'
            self.store.set_setting('assets:' + self.account, value)
            with self.subTest(field=field):
                self.assert_refused_without_mutation()

    def test_saved_identity_cannot_silently_be_rebound_after_account_role_or_server_change(self):
        self.save()
        for role_id, server in (('84', 1), ('42', 2)):
            assets, summary, _ = fixture_assets(role_id=role_id, server_id=server)
            self.store.mark_account(self.account, 'verified', summary)
            self.store.set_setting('assets:' + self.account, assets)
            with self.subTest(role_id=role_id, server=server):
                self.assert_refused_without_mutation()

    def test_string_and_numeric_server_ids_are_the_same_known_server(self):
        value = self.store.setting('assets:' + self.account)
        value['role']['serverId'] = '1'
        self.store.set_setting('assets:' + self.account, value)
        self.assertEqual(self.save()['serverId'], 1)
        self.assertNotIn('equipment_binding_changed', self.preview()['blocked'])

    def test_target_preview_remains_non_executing_with_unknown_costs(self):
        preview = self.save()['previews']['101:1']
        self.assertTrue(preview['goalSatisfied'])
        self.assertEqual(preview['equipment']['lockedCount'], 1)
        self.assertTrue(preview['saveAllowed'])
        self.assertFalse(preview['executable'])
        self.assertEqual(preview['actions'], [])
        self.assertIn('current_cost_rules_unverified', preview['blocked'])
        self.assertIsNone(preview['material']['availableQuantity'])

    def test_changed_equipment_blocks_and_hides_old_equipment_observations_until_resaved(self):
        self.save()
        value = self.store.setting('assets:' + self.account)
        value['refining']['rows'][0]['equipId'] = 9999
        self.store.set_setting('assets:' + self.account, value)
        preview = self.preview()
        self.assertIn('equipment_binding_changed', preview['blocked'])
        self.assertIsNone(preview['goalSatisfied'])
        self.assertIsNone(preview['equipment']['equipId'])
        self.assertEqual(self.save()['rules']['101:1']['equipId'], 9999)

    def test_account_identity_or_game_change_blocks_even_when_cached_assets_are_unchanged(self):
        self.save()
        original = self.store.accounts()
        own = next(r for r in original if r['id'] == self.account)
        for field in ('roleId', 'serverId', 'game'):
            self.store.mark_account(self.account, 'verified', own['summary'])
            self.store.execute('UPDATE accounts SET game=? WHERE id=?', ('创世', self.account))
            if field == 'game':
                self.store.execute('UPDATE accounts SET game=? WHERE id=?', ('无双', self.account))
            else:
                summary = dict(own['summary'], **{field: '84' if field == 'roleId' else 2})
                self.store.mark_account(self.account, 'verified', summary)
            with self.subTest(field=field):
                preview = self.preview()
                self.assertIn('equipment_binding_changed', preview['blocked'])
                self.assertIsNone(preview['goalSatisfied'])

    def test_freshness_boundary_old_missing_or_future_snapshots_block_without_spending(self):
        self.save()
        for timestamp, stale in ((NOW, False), (NOW - 900, False), (NOW - 901, True),
                                 (None, True), (True, True), (NOW + 5, False), (NOW + 6, True)):
            self.assets(observedAt=timestamp)
            preview = self.preview()
            with self.subTest(timestamp=timestamp):
                self.assertEqual('snapshot_stale' in preview['blocked'], stale)
                self.assertFalse(preview['executable'])
                self.assertEqual(preview['actions'], [])

    def test_unknown_policy_fields_or_untrusted_lock_setting_do_not_change_any_table(self):
        for p in (dict(fixture_policy(), seed='SECRET'),
                  dict(fixture_policy(), unlock=True),
                  dict(fixture_policy(), preserveLocks=False)):
            with self.subTest(policy=p):
                self.assert_refused_without_mutation(policy=p)

    def test_saved_settings_and_previews_do_not_include_credentials_or_raw_seed(self):
        result = self.save()
        rendered = json.dumps(result, ensure_ascii=False)
        for forbidden in (TOKEN, AUTH, '987654321', '"seed"', '"credentials"', 'roleToken'):
            self.assertNotIn(forbidden, rendered)


if __name__ == '__main__':
    unittest.main()
