"""Local, one-account Hope signup and first merge with a shared request pace."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import re
import sys
import time
from pathlib import Path

import hope_direct
import hope_pet_rules
import hope_register
import hope_starter


class RequestPacer:
    def __init__(self, interval: float):
        self.interval = interval
        self.last_start = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            delay = self.interval - (time.monotonic() - self.last_start)
            if delay > 0:
                await asyncio.sleep(delay)
            self.last_start = time.monotonic()


def install_pacer(pacer: RequestPacer):
    original_response = hope_direct.response
    original_request = hope_direct.HopeRoleClient.request

    async def paced_response(*args, **kwargs):
        await pacer.wait()
        return await original_response(*args, **kwargs)

    async def paced_request(self, *args, **kwargs):
        await pacer.wait()
        return await original_request(self, *args, **kwargs)

    for module in (hope_direct, hope_register, hope_pet_rules, hope_starter):
        module.response = paced_response
    hope_direct.HopeRoleClient.request = paced_request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account', help='one explicitly selected unused account')
    parser.add_argument('--interval', type=float, default=8.0,
                        help='minimum seconds between outbound requests (default: 8)')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account):
        parser.error('account must match a valid account name')
    if args.account in hope_direct.EXCLUDED_ACCOUNTS:
        parser.error('this account is excluded')
    if not 5 <= args.interval <= 60:
        parser.error('interval must be between 5 and 60 seconds')
    receipts = Path(__file__).resolve().parents[2] / 'receipts'
    if (receipts / args.account).exists():
        parser.error('this account already has local receipts; inspect before another run')
    password = getpass.getpass('新账号密码（输入不显示）：')
    invite = getpass.getpass('邀请码（输入不显示）：')
    if not 6 <= len(password) <= 128 or not 1 <= len(invite) <= 128:
        parser.error('password or invitation code has invalid length')
    install_pacer(RequestPacer(args.interval))
    try:
        asyncio.run(hope_starter.run_accounts([args.account], password, invite,
                                               receipts, 'onboard', 1, 0))
    except (hope_direct.DirectError, hope_direct.GameError) as exc:
        hope_direct.report('blocked', account=args.account,
                           reason=getattr(exc, 'kind', str(exc)))
        return 1
    except Exception as exc:
        hope_direct.report('blocked', account=args.account, reason=type(exc).__name__)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
