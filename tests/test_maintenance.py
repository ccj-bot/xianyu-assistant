import asyncio
from contextlib import closing
import datetime as dt
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from maintenance import database_backup, backup_tick, run_backup
from storage import Store


class BackupTests(unittest.IsolatedAsyncioTestCase):
    async def test_online_snapshot_contains_committed_wal_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            try:
                store.set_setting('fixture', {'value': 42})
                source = Path(tmp).resolve() / 'assistant.sqlite3'
                result = await asyncio.to_thread(database_backup, source, '2026-10-30')
                with closing(sqlite3.connect(source.parent / 'backups' / result['file'])) as snapshot:
                    self.assertEqual(snapshot.execute('PRAGMA quick_check').fetchone()[0], 'ok')
                    self.assertIn('42', snapshot.execute("SELECT value FROM settings WHERE key='fixture'").fetchone()[0])
                self.assertEqual(store.setting('fixture'), {'value': 42})
                self.assertFalse(list(source.parent.glob('backups/*.tmp')))
            finally:
                store.db.close()

    async def test_daily_tick_deduplicates_and_failure_keeps_previous_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            runner = SimpleNamespace(store=store, maintenance_task=None)
            try:
                backup_tick(runner)
                first = runner.maintenance_task
                backup_tick(runner)
                self.assertIs(first, runner.maintenance_task)
                await first
                backup_tick(runner)
                self.assertIs(first, runner.maintenance_task)
                status = store.setting('dailyBackup')
                self.assertEqual(status['state'], 'done')
                target = Path(tmp) / 'backups' / status['file']
                original = target.read_bytes()
                with patch('maintenance.database_backup', side_effect=OSError):
                    await run_backup(store, status['day'])
                self.assertEqual(target.read_bytes(), original)
                self.assertEqual(store.setting('dailyBackup')['state'], 'failed')
                backup_tick(runner)
                self.assertIs(first, runner.maintenance_task)
            finally:
                store.db.close()

    async def test_retention_only_removes_old_owned_daily_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            source = Path(tmp).resolve() / 'assistant.sqlite3'
            folder = source.parent / 'backups'
            folder.mkdir()
            untouched = folder / 'manual.sqlite3'
            untouched.write_bytes(b'preserve')
            try:
                for n in range(16):
                    day = (dt.date(2026, 10, 1) + dt.timedelta(days=n)).isoformat()
                    database_backup(source, day)
                self.assertEqual(len(list(folder.glob('assistant-*.sqlite3'))), 14)
                self.assertEqual(untouched.read_bytes(), b'preserve')
            finally:
                store.db.close()
