"""Serialize Hope web logins and payment pages across local Python processes."""
from __future__ import annotations

import asyncio
import errno
import msvcrt
import os
import sys
import tempfile
from pathlib import Path


LOCK_PATH = Path(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()) / 'XianyuAssistant' / 'hope-web-session.lock'
SIGNUP_LOCK_PATH = LOCK_PATH.with_name('hope-signup-gap.lock')


class SessionGate:
    def __init__(self, path=LOCK_PATH):
        self.path = Path(path)
        self.lock = asyncio.Lock()
        self.owner = None
        self.depth = 0
        self.file = None

    async def __aenter__(self):
        task = asyncio.current_task()
        if self.owner is not task:
            await self.lock.acquire()
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.file = self.path.open('a+b')
                self.file.seek(0, 2)
                if self.file.tell() == 0:
                    self.file.write(b'0')
                    self.file.flush()
                while True:
                    self.file.seek(0)
                    try:
                        msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN) and exc.winerror not in (33, 36):
                            raise
                        await asyncio.sleep(0.05)
                self.owner = task
            except BaseException:
                if self.file is not None:
                    self.file.close()
                    self.file = None
                self.lock.release()
                raise
        self.depth += 1
        return self

    async def __aexit__(self, *_):
        self.depth -= 1
        if self.depth == 0:
            self.owner = None
            try:
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self.file.close()
                self.file = None
                self.lock.release()
            # File-lock pollers need an unlocked window before this process
            # starts its next web phase; their retry period is 50 ms.
            await asyncio.sleep(0.06)


GATE = SessionGate()
SIGNUP_GATE = SessionGate(SIGNUP_LOCK_PATH)
_installed = False


def install():
    """Wrap loaded Hope login aliases; callers hold GATE around payment sessions."""
    global _installed
    if _installed:
        return
    import hope_direct
    original = hope_direct.web_login

    async def login(*args, **kwargs):
        async with GATE:
            return await original(*args, **kwargs)

    for name, module in tuple(sys.modules.items()):
        if (name.startswith('hope_') or name == 'zero_pack_recovery') and getattr(module, 'web_login', None) is original:
            module.web_login = login
    _installed = True
