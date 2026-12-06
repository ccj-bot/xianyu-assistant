"""Retry a definitively rejected Hope signup once, with separate receipts."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import aiohttp

from hope_direct import BLOCKED_LOGIN_ACCOUNTS, DirectError, GATEWAY, ORIGIN, PublicResolver, game_snapshot, number, official_gateway, report, require_private_retirements, response, web_login
from hope_register import event, rejection


async def run(account: str, password: str, invite: str, root: Path):
    require_private_retirements()
    if account in BLOCKED_LOGIN_ACCOUNTS:
        raise DirectError('account_excluded')
    folder = root / account
    original = folder / 'direct-register.jsonl'
    if not original.is_file():
        raise DirectError('original_registration_receipt_missing')
    rows = [json.loads(line) for line in original.read_text(encoding='utf-8').splitlines()]
    last = rows[-1] if rows else {}
    if (last.get('account') != account or last.get('stage') != 'register_rejected'
            or last.get('reason') != 'signup_rejected'):
        raise DirectError('original_rejection_not_verified')
    file = folder / 'direct-register-retry.jsonl'
    if file.exists():
        raise DirectError('retry_already_attempted_check_receipt')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        zone = await official_gateway(session)
        try:
            log = file.open('x', encoding='utf-8')
        except FileExistsError:
            raise DirectError('retry_already_attempted_check_receipt') from None
        with log:
            event(log, account, 'retry_submitted')
            try:
                reply = await response(session, 'POST', GATEWAY + '/register',
                    headers={'Origin': ORIGIN, 'Referer': GATEWAY + '/register'},
                    json={'account': account, 'password': password, 'inviteCode': invite})
            except DirectError as exc:
                event(log, account, 'retry_unconfirmed', reason=str(exc))
                raise
            if isinstance(reply, dict) and reply.get('success') is False:
                reason = rejection(reply)
                event(log, account, 'retry_rejected', reason=reason,
                      code=reply.get('code') if type(reply.get('code')) is int else None)
                raise DirectError(reason)
            if not isinstance(reply, dict) or reply.get('success') is not True or reply.get('account') != account:
                event(log, account, 'retry_unconfirmed', reason='unexpected_reply')
                raise DirectError('unexpected_reply')
            event(log, account, 'registered')
            login = await web_login(session, account, password, zone)
            role_id, token = number(login.get('roleId')), login.get('roleToken')
            if not role_id or not isinstance(token, str):
                raise DirectError('registered_role_not_verified')
            await game_snapshot(role_id, token, 'x')
            event(log, account, 'role_verified', role_id=role_id)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account):
        parser.error('expected explicit account')
    password = sys.stdin.readline().rstrip('\r\n')
    invite = sys.stdin.readline().strip()
    if not 6 <= len(password) <= 128 or not 1 <= len(invite) <= 128:
        parser.error('expected password and invite on stdin')
    try:
        asyncio.run(run(args.account, password, invite, args.receipts))
    except DirectError as exc:
        report('blocked', account=args.account, reason=str(exc))
    except Exception as exc:
        report('blocked', account=args.account, reason=type(exc).__name__)
    else:
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
