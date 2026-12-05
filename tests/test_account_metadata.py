"""Display metadata changes and relogin preservation; no game connections."""
from copy import deepcopy
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from storage import ACCOUNT_METADATA_PREFIX, Store, validate_account_metadata


def credentials(provider='cs', *, server=1, token='fixture-token', url='ws://offline.invalid/agent'):
    return {'sessionProvider': provider, 'serverId': server,
            'roleToken': token, 'url': url}


def summary(provider='cs', *, server=1, role='42'):
    return {'roleId': role, 'serverId': server, 'sessionProvider': provider,
            'name': 'fixture role name', 'level': 10}


GAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想'}


class MetadataValidationTest(unittest.TestCase):
    def test_only_nonempty_strings_are_accepted_with_chinese_errors(self):
        for field in ('label', 'group'):
            for value in (None, True, False, 0, 1.2, {}, [], b'fixture', '', '   ', '\u3000'):
                with self.subTest(field=field, value=value):
                    values = {'label': 'fixture', 'group': 'fixture-group', field: value}
                    with self.assertRaisesRegex(ValueError, '[\u4e00-\u9fff]'):
                        validate_account_metadata(**values)

    def test_trimmed_unicode_names_and_exact_limits_are_preserved(self):
        self.assertEqual(validate_account_metadata('  盐场小号一\u3000', '\u3000一团 '),
                         ('盐场小号一', '一团'))
        self.assertEqual(validate_account_metadata(' ' + '备' * 80 + ' ', '分' * 50),
                         ('备' * 80, '分' * 50))
        for label, group in (('备' * 81, '分组'), ('备注', '分' * 51)):
            with self.subTest(label_length=len(label), group_length=len(group)):
                with self.assertRaisesRegex(ValueError, '不能超过'):
                    validate_account_metadata(label, group)

    def test_controls_and_hidden_formatting_are_rejected_before_trimming(self):
        controls = ('\x00', '\n', '\r', '\t', '\x1f', '\x7f', '\x85',
                    '\u200b', '\u202e', '\u2028', '\u2029', '\ud800')
        for char in controls:
            for value in (char + 'fixture', 'fixture' + char, 'fix' + char + 'ture'):
                for field in ('label', 'group'):
                    with self.subTest(control=repr(char), field=field, value=repr(value)):
                        values = {'label': 'fixture', 'group': 'fixture-group', field: value}
                        with self.assertRaisesRegex(ValueError, '控制字符'):
                            validate_account_metadata(**values)


class AccountMetadataTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def account(self, provider='cs', *, role='42', label='initial', group='initial-group',
                token='fixture-token', server=1):
        return self.store.save_verified_account(label, GAMES[provider], group,
            credentials(provider, server=server, token=token),
            summary(provider, server=server, role=role))

    def raw(self, account_id):
        return self.store.rows('SELECT * FROM accounts WHERE id=?', (account_id,))[0]

    def history(self, account_id, *, state='done'):
        self.store.execute('INSERT INTO jobs(id,action,state,created_at) VALUES(?,?,?,?)',
                           ('fixture-history', 'daily', state, 'fixture-time'))
        self.store.execute('INSERT INTO items(job_id,account_id,state,note) VALUES(?,?,?,?)',
                           ('fixture-history', account_id, state, 'keep item history'))
        self.store.log('fixture-history', account_id, 'keep event history')
        self.store.set_setting('follow:' + account_id, {'leaderRoleId': '999', 'speed': True})
        self.store.set_setting('club:' + account_id, {'legionId': '88', 'members': []})
        self.store.set_setting('salt:' + account_id, {'note': 'fixture field state'})

    def test_edit_only_changes_display_columns_and_returns_no_secret(self):
        account = self.account()
        self.history(account)
        before = self.raw(account)
        preserved_tables = {name: self.store.rows('SELECT * FROM ' + name)
                            for name in ('jobs', 'items', 'events', 'settings')}
        with patch('storage.protect', side_effect=AssertionError('metadata must not decrypt credentials')):
            result = self.store.update_account_metadata(account, '  盐场副队1  ', ' 一团 ')
        after = self.raw(account)
        for key, value in before.items():
            self.assertEqual(after[key], {'label': '盐场副队1', 'group_name': '一团'}.get(key, value), key)
        self.assertEqual(set(result), {'id', 'label', 'game', 'group_name',
                                      'state', 'summary', 'checked_at'})
        self.assertEqual(result, self.store.accounts()[0])
        self.assertNotIn('fixture-token', str(result))
        self.assertEqual(self.store.setting(ACCOUNT_METADATA_PREFIX + account), True)
        for name in ('jobs', 'items', 'events'):
            self.assertEqual(self.store.rows('SELECT * FROM ' + name), preserved_tables[name])
        self.assertEqual(self.store.rows('SELECT * FROM settings WHERE key<>?',
            (ACCOUNT_METADATA_PREFIX + account,)), preserved_tables['settings'])

    def test_busy_jobs_allow_edits_without_changing_state_or_history(self):
        account = self.account()
        self.history(account, state='queued')
        for state in ('queued', 'running', 'paused'):
            with self.subTest(state=state):
                self.store.execute('UPDATE jobs SET state=?', (state,))
                self.store.execute('UPDATE items SET state=?', (state,))
                before = self.raw(account)
                result = self.store.update_account_metadata(account, 'edit-' + state, 'group-' + state)
                self.assertTrue(self.store.busy(account))
                self.assertEqual(self.store.rows('SELECT state FROM jobs')[0]['state'], state)
                self.assertEqual(self.store.rows('SELECT state,note FROM items')[0],
                                 {'state': state, 'note': 'keep item history'})
                for key in before.keys() - {'label', 'group_name'}:
                    self.assertEqual(self.raw(account)[key], before[key], key)
                self.assertEqual(result['state'], 'verified')

    def test_missing_accounts_raise_controlled_error_and_create_no_marker(self):
        for account_id in ('missing', '', None, 1, ['missing']):
            with self.subTest(account_id=account_id):
                with self.assertRaisesRegex(ValueError, '账号不存在'):
                    self.store.update_account_metadata(account_id, 'fixture', 'fixture-group')
        self.assertEqual(self.store.rows('SELECT * FROM settings'), [])
        self.assertEqual(self.store.accounts(), [])

    def test_invalid_edit_is_atomic_and_does_not_mark_existing_account(self):
        account = self.account()
        before = self.raw(account)
        for label, group in ((None, 'valid'), ('valid', 5), (' ', 'valid'),
                             ('valid', ' '), ('x' * 81, 'valid'), ('valid', 'x' * 51),
                             ('valid\n', 'valid'), ('valid', '\tvalid')):
            with self.subTest(label=repr(label), group=repr(group)):
                with self.assertRaises(ValueError):
                    self.store.update_account_metadata(account, label, group)
                self.assertEqual(self.raw(account), before)
                self.assertIsNone(self.store.setting(ACCOUNT_METADATA_PREFIX + account))

    def test_marker_write_failure_rolls_back_the_metadata_change(self):
        account = self.account()
        before = self.raw(account)
        self.store.db.execute("CREATE TRIGGER reject_fixture_marker BEFORE INSERT ON settings "
            "WHEN NEW.key LIKE 'accountMetadata:%' "
            "BEGIN SELECT RAISE(ABORT, 'fixture marker failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.update_account_metadata(account, 'must rollback', 'must rollback')
        self.assertEqual(self.raw(account), before)
        self.assertIsNone(self.store.setting(ACCOUNT_METADATA_PREFIX + account))
        self.assertFalse(self.store.db.in_transaction)

    def test_metadata_strings_are_bound_parameters(self):
        account = self.account()
        label = "小号'); DELETE FROM accounts; --"
        group = "分组'; DROP TABLE settings; --"
        result = self.store.update_account_metadata(account, label, group)
        self.assertEqual((result['label'], result['group_name']), (label, group))
        self.assertEqual(len(self.store.accounts()), 1)
        self.assertIs(self.store.setting(ACCOUNT_METADATA_PREFIX + account), True)

    def test_verified_relogin_preserves_explicit_metadata_and_rotates_session(self):
        for provider in GAMES:
            with self.subTest(provider=provider):
                account = self.account(provider)
                self.store.update_account_metadata(account, 'edited-' + provider, 'edited-group')
                before = self.raw(account)
                creds = credentials(provider, token='rotated-fixture-token')
                observed = {**summary(provider), 'level': 20}
                inputs = deepcopy((creds, observed))
                result = self.store.save_verified_account('login form label', GAMES[provider],
                    'login form group', creds, observed)
                self.assertEqual(result, account)
                after = self.store.account(account)
                self.assertEqual((after['label'], after['group_name']), ('edited-' + provider, 'edited-group'))
                self.assertEqual(after['credentials']['roleToken'], 'rotated-fixture-token')
                self.assertEqual(after['summary']['level'], 20)
                self.assertEqual(after['state'], 'verified')
                self.assertEqual(after['fingerprint'], before['fingerprint'])
                self.assertEqual((creds, observed), inputs)
        self.assertEqual(len(self.store.accounts()), 3)

    def test_unedited_verified_relogin_keeps_existing_replacement_behavior(self):
        account = self.account()
        result = self.store.save_verified_account('new login label', '创世', 'new login group',
            credentials(token='rotated-fixture'), summary())
        self.assertEqual(result, account)
        after = self.store.account(account)
        self.assertEqual((after['label'], after['group_name']), ('new login label', 'new login group'))
        self.assertIsNone(self.store.setting(ACCOUNT_METADATA_PREFIX + account))

    def test_legacy_import_refresh_preserves_only_explicit_edits(self):
        for edited in (False, True):
            with self.subTest(edited=edited):
                fingerprint = 'legacy:' + str(edited)
                account = self.store.save_account('old import', '创世', 'old group',
                    credentials(), fingerprint)
                self.store.mark_account(account, 'verified', summary())
                if edited:
                    self.store.update_account_metadata(account, 'saved edit', 'saved group')
                result = self.store.save_account('new import', '创世', 'new group',
                    credentials(token='rotated-import-fixture'), fingerprint)
                self.assertEqual(result, account)
                after = self.store.account(account)
                expected = ('saved edit', 'saved group') if edited else ('new import', 'new group')
                self.assertEqual((after['label'], after['group_name']), expected)
                self.assertEqual(after['credentials']['roleToken'], 'rotated-import-fixture')
                self.assertEqual(after['state'], 'awaiting')
                self.assertEqual(after['summary'], {})

    def test_edited_legacy_identity_upgrade_preserves_id_and_history(self):
        account = self.store.save_account('legacy', '创世', 'legacy-group',
                                           credentials(), 'legacy-fingerprint')
        self.store.mark_account(account, 'verified', summary())
        self.store.update_account_metadata(account, 'kept legacy note', 'kept legacy group')
        self.history(account)
        before = {name: self.store.rows('SELECT * FROM ' + name)
                  for name in ('jobs', 'items', 'events', 'settings')}
        result = self.store.save_verified_account('login label', '创世', 'login group',
                                                  credentials(token='new-token'), summary())
        self.assertEqual(result, account)
        after = self.store.account(account)
        self.assertEqual((after['label'], after['group_name']), ('kept legacy note', 'kept legacy group'))
        self.assertTrue(after['fingerprint'].startswith('verified:'))
        for name, rows in before.items():
            self.assertEqual(self.store.rows('SELECT * FROM ' + name), rows)

    def test_edit_marker_is_per_account_and_does_not_cross_role_or_server(self):
        edited = self.account(role='42', server=1)
        other_role = self.account(role='43', server=1)
        other_server = self.account(role='42', server=2)
        self.store.update_account_metadata(edited, 'specific note', 'specific group')
        for account, role, server in ((other_role, '43', 1), (other_server, '42', 2)):
            result = self.store.save_verified_account('refreshed note', '创世', 'refreshed group',
                credentials(server=server), summary(server=server, role=role))
            self.assertEqual(result, account)
            safe = next(row for row in self.store.accounts() if row['id'] == account)
            self.assertEqual((safe['label'], safe['group_name']), ('refreshed note', 'refreshed group'))
        self.assertEqual(self.store.account(edited)['label'], 'specific note')

    def test_only_real_boolean_marker_enables_preservation(self):
        account = self.account()
        self.store.set_setting(ACCOUNT_METADATA_PREFIX + account, 'true')
        self.store.save_verified_account('new label', '创世', 'new group', credentials(), summary())
        self.assertEqual(self.store.account(account)['label'], 'new label')

    def test_restart_preserves_explicit_edit_without_schema_migration(self):
        account = self.account()
        columns_before = self.store.rows('PRAGMA table_info(accounts)')
        self.store.update_account_metadata(account, 'persistent edit', 'persistent group')
        self.store.db.close()
        self.store = Store(self.temp.name)
        self.assertEqual(self.store.rows('PRAGMA table_info(accounts)'), columns_before)
        result = self.store.save_verified_account('fresh form', '创世', 'fresh group',
                                                   credentials(token='fresh-token'), summary())
        self.assertEqual(result, account)
        self.assertEqual(self.store.account(account)['label'], 'persistent edit')
        self.assertIs(self.store.setting(ACCOUNT_METADATA_PREFIX + account), True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
