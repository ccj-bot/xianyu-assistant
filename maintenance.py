"""Daily online SQLite snapshots, off the request loop, in the private data tree."""
import asyncio
from contextlib import closing
import datetime as dt
from pathlib import Path
import sqlite3
import time


def database_backup(source, day):
    source = Path(source)
    folder = source.parent / 'backups'
    folder.mkdir(exist_ok=True)
    target = folder / ('assistant-' + day + '.sqlite3')
    temporary = target.with_suffix('.sqlite3.tmp')
    deadline = time.monotonic() + 60

    def progress(*_):
        if time.monotonic() > deadline:
            raise TimeoutError('Database backup exceeded 60 seconds')

    try:
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=5)) as reader:
            with closing(sqlite3.connect(temporary)) as writer:
                reader.backup(writer, pages=128, progress=progress, sleep=.05)
                if writer.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Backup integrity check failed')
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    # Only this module's dated snapshots are eligible; deployment backups stay intact.
    snapshots = sorted(p for p in folder.glob('assistant-????-??-??.sqlite3')
                       if p.name[10:-8] < day)
    for old in snapshots[:-13]:
        old.unlink()
    return {'day': day, 'file': target.name, 'bytes': target.stat().st_size,
            'checked': 'ok', 'completedAt': int(time.time())}


async def run_backup(store, day):
    source = store.db.execute('PRAGMA database_list').fetchone()[2]
    try:
        result = await asyncio.to_thread(database_backup, source, day)
    except Exception as error:
        store.set_setting('dailyBackup', {**store.setting('dailyBackup', {}),
            'state': 'failed', 'error': type(error).__name__, 'retryAt': time.time() + 3600})
        store.log(None, None, '每日备份失败，一小时后重试：' + type(error).__name__, 'warning')
    else:
        store.set_setting('dailyBackup', {**result, 'state': 'done'})


def backup_tick(runner):
    if runner.maintenance_task and not runner.maintenance_task.done():
        return
    day = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat()
    status = runner.store.setting('dailyBackup', {})
    if status.get('day') == day and status.get('state') == 'done':
        return
    if status.get('retryAt', 0) > time.time():
        return
    runner.maintenance_task = asyncio.create_task(run_backup(runner.store, day))
