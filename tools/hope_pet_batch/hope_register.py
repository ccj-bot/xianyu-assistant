"""Register one Hope account through the game's public signup form."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from hope_direct import (
    BLOCKED_LOGIN_ACCOUNTS, DirectError, GATEWAY, ORIGIN, PublicResolver, game_snapshot, number,
    official_gateway, report, require_private_retirements, response, web_login,
)


@dataclass(frozen=True)
class RegisteredRole:
    account: str
    role_id: int
    token: str = field(repr=False)


def event(file, account, stage, **details):
    row = {'at': datetime.now(timezone.utc).isoformat(), 'account': account,
           'stage': stage, **details}
    file.write(json.dumps(row, ensure_ascii=True) + '\n')
    file.flush()
    os.fsync(file.fileno())
    report(stage, account=account, **details)


def rejection(reply):
    message = ' '.join(str(reply.get(k) or '') for k in ('error', 'message', 'msg')).lower()
    if any(word in message.lower() for word in ('captcha', '验证码', '安全校验')):
        return 'verification_required'
    if (str(reply.get('code')) == '429'
            or any(word in message for word in ('rate limit', 'too many', '频繁', '限流',
                                               '注册上限', '注册次数', '稍后再试', '操作过快', '请求过快'))):
        return 'signup_rate_limited'
    if '邀请码' in message:
        return 'invite_rejected'
    if '已存在' in message or '已注册' in message or '占用' in message:
        return 'account_already_exists'
    return 'signup_rejected'


async def register(account, password, invite, receipts_root, *, retry_rejected=True,
                   deadline: datetime | None = None):
    require_private_retirements()
    if deadline is not None and datetime.now(timezone.utc) >= deadline:
        raise DirectError('registration_deadline_reached')
    if account in BLOCKED_LOGIN_ACCOUNTS:
        raise DirectError('account_excluded')
    receipt = receipts_root / account / 'direct-register.jsonl'
    if receipt.exists():
        raise DirectError('signup_already_attempted_check_receipt')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session)
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise DirectError('registration_deadline_reached')
        receipt.parent.mkdir(parents=True, exist_ok=True)
        try:
            log = receipt.open('x', encoding='utf-8')
        except FileExistsError:
            raise DirectError('signup_already_attempted_check_receipt') from None
        with log:
            for attempt in (1, 2):
                if deadline is not None and datetime.now(timezone.utc) >= deadline:
                    raise DirectError('registration_deadline_reached')
                event(log, account, 'register_submitted' if attempt == 1 else 'register_retry_submitted')
                try:
                    reply = await response(session, 'POST', GATEWAY + '/register',
                        headers={'Origin': ORIGIN, 'Referer': GATEWAY + '/register'},
                        json={'account': account, 'password': password, 'inviteCode': invite})
                except DirectError as exc:
                    event(log, account, 'register_unconfirmed', reason=str(exc))
                    raise
                if isinstance(reply, dict) and reply.get('success') is False:
                    reason = rejection(reply)
                    event(log, account, 'register_rejected', reason=reason, attempt=attempt)
                    if retry_rejected and reason == 'signup_rejected' and attempt == 1:
                        await asyncio.sleep(1.5)
                        continue
                    raise DirectError(reason)
                if not isinstance(reply, dict) or reply.get('success') is not True or reply.get('account') != account:
                    event(log, account, 'register_unconfirmed', reason='unexpected_signup_receipt')
                    raise DirectError('unexpected_signup_receipt')
                break
            event(log, account, 'registered')
            login = await web_login(session, account, password, region)
            role_id, token = number(login.get('roleId')), login.get('roleToken')
            if not role_id or not isinstance(token, str) or not 0 < len(token) <= 16000:
                raise DirectError('registered_game_role_not_yet_verified')
            await game_snapshot(role_id, token, 'x')
            event(log, account, 'role_verified', role_id=role_id)
            return RegisteredRole(account, role_id, token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account):
        parser.error('expected one explicitly selected account')
    password = sys.stdin.readline().rstrip('\r\n')
    invite = sys.stdin.readline().strip()
    if not 6 <= len(password) <= 128 or not 1 <= len(invite) <= 128:
        parser.error('expected password and invitation code on two input lines')
    try:
        asyncio.run(register(args.account, password, invite, args.receipts))
    except DirectError as exc:
        report('blocked', account=args.account, reason=str(exc))
    except Exception as exc:
        # Some network exceptions include the credential-bearing connection URL.
        report('blocked', account=args.account, reason=type(exc).__name__)
    else:
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
