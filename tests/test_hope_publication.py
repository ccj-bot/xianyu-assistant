"""Offline checks for the published Hope entry points and local account guard."""

import tempfile
import unittest
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools' / 'hope_pet_batch'))

import hope_direct
import hope_batch_report
import hope_random_batch
import hope_register
import hope_register_retry
import hope_starter


class HopePublicationSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_requires_local_exclusion_file_before_network(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder) / 'account-retirements.json'
            with patch.object(hope_direct, 'RETIREMENTS_PATH', missing):
                with self.assertRaisesRegex(hope_direct.DirectError, 'missing_local_account_exclusions'):
                    await hope_direct.web_login(None, 'fixture-user', 'x', {})

    async def test_registration_requires_local_exclusion_file_before_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(hope_direct, 'RETIREMENTS_PATH', root / 'account-retirements.json'):
                with self.assertRaisesRegex(hope_direct.DirectError, 'missing_local_account_exclusions'):
                    await hope_register.register('fixture-user', 'x', 'invite', root)
            self.assertEqual(list(root.iterdir()), [])

    async def test_retry_requires_local_exclusion_file_before_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(hope_direct, 'RETIREMENTS_PATH', root / 'account-retirements.json'):
                with self.assertRaisesRegex(hope_direct.DirectError, 'missing_local_account_exclusions'):
                    await hope_register_retry.run('fixture-user', 'x', 'invite', root)
            self.assertEqual(list(root.iterdir()), [])

    async def test_game_connection_requires_local_exclusion_file(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(hope_direct, 'RETIREMENTS_PATH', Path(folder) / 'account-retirements.json'):
                with self.assertRaisesRegex(hope_direct.DirectError, 'missing_local_account_exclusions'):
                    hope_direct.game_credentials('fixture-token')

    async def test_first_merge_uses_explicit_existing_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(hope_starter, 'run', new_callable=AsyncMock) as run:
                run.return_value = False
                await hope_starter.run_accounts(['fixture-user'], 'x', '', Path(folder),
                                                'first-merge', 1, 0)
            self.assertEqual(run.await_args.args[3], 'existing')

    async def test_batch_uses_example_or_runtime_prefix(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            receipts = root / 'receipts'
            batches = root / 'batches'
            receipts.mkdir()
            batches.mkdir()
            _, sample = hope_random_batch.manifest_for('sample01', 3, receipts, batches, 0)
            _, custom = hope_random_batch.manifest_for('custom01', 3, receipts, batches, 0,
                                                       prefixes=('alpha0',))
            self.assertTrue(all(re.fullmatch(r'hope0[1-9][0-9]{4}', name)
                                for name in sample['accounts']))
            self.assertTrue(all(re.fullmatch(r'alpha0[1-9][0-9]{4}', name)
                                for name in custom['accounts']))

    async def test_report_handles_unbatched_accounts_without_historical_ranges(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            receipts = root / 'receipts'
            receipts.mkdir()
            (receipts / 'fixture-user').mkdir()
            batches = root / 'batches'
            batches.mkdir()
            with patch.object(hope_batch_report, 'require_private_retirements'):
                with patch.object(hope_batch_report, 'summarize', return_value=({}, [{}])) as summarize:
                    hope_batch_report.collect(receipts, batches)
            self.assertEqual(summarize.call_args.args[2], ['fixture-user'])


if __name__ == '__main__':
    unittest.main()
