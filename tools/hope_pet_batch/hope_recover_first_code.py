"""Resume a new Hope role after verifying the first egg code did not land."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import aiohttp

from hope_direct import (
    DirectError, GameError, PublicResolver, ROLE_ARGS, game_credentials, number,
    official_gateway, report, response, web_login,
)
from hope_register import event
from hope_pet_rules import check_rules
from hope_starter import (
    CODES, REDEEM, StarterClient, account_registered,
    action, apply, snapshot,
)


EMPTY = {'red_boxes': 0, 'gold_boxes': 0, 'pets': {}}


def verifies_unclaimed(role, role_id, state):
    if (not isinstance(role, dict) or number(role.get('roleId', role.get('id'))) != role_id
            or state != EMPTY or type(role.get('coin')) is not int or role['coin'] != 0):
        return False
    markers = {f'cdk:{code.lower()}_0' for code in CODES}
    stats = role.get('statistics')
    return isinstance(stats, dict) and not any(
        isinstance(key, str) and key.lower() in markers for key in stats)


async def run(account: str, password: str, root: Path, *, allow_auth_readback=False) -> None:
    receipt = root / account / 'direct-first-merge.jsonl'
    if not receipt.is_file():
        raise DirectError('first_merge_receipt_missing')
    rows = [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines()]
    auth_failed = bool(allow_auth_readback and rows and rows[-1].get('reason') == 'authentication'
                       and rows[-1].get('code') is None)
    exact_rejection = bool(rows and rows[-1].get('reason') == 'rejected'
                           and rows[-1].get('code') == 1001)
    if (len(rows) != 3 or rows[0].get('stage') != 'starter_begin'
            or rows[0].get('mode') != 'new' or rows[0].get('account') != account
            or rows[1].get('stage') != 'action_submitted'
            or rows[1].get('step') != 'redeem_1' or rows[1].get('account') != account
            or rows[2].get('stage') != 'action_unverified'
            or rows[2].get('step') != 'redeem_1' or rows[2].get('account') != account
            or not (auth_failed or exact_rejection)
            or auth_failed and rows[1].get('before') != EMPTY):
        raise DirectError('recovery_receipt_not_exact')
    role_id = rows[0].get('role_id')
    if not account_registered(root, account, role_id):
        raise DirectError('registration_not_verified')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session)
        version, _ = await check_rules(session)
        if version != rows[0].get('rules_version'):
            raise DirectError('recovery_rules_version_changed')
        login = await web_login(session, account, password, region)
        token = login.get('roleToken')
        if number(login.get('roleId')) != role_id or not isinstance(token, str):
            raise DirectError('role_not_verified')
    async with StarterClient(game_credentials(token, 'x')) as client:
        state = await snapshot(client, role_id)
        if state != EMPTY:
            raise DirectError('rejected_code_inventory_changed')
        if auth_failed:
            raw = await client.request('role_getroleinfo', ROLE_ARGS)
            role = raw.get('role', raw) if isinstance(raw, dict) else None
            if not verifies_unclaimed(role, role_id, state):
                raise DirectError('first_code_redemption_still_uncertain')
        if [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines()] != rows:
            raise DirectError('recovery_receipt_changed')
        with receipt.open('a', encoding='utf-8') as log:
            event(log, account, 'recovery_begin',
                  reason='first_code_unclaimed_readback' if auth_failed else 'first_code_rejected_1001',
                  role_id=role_id, before=state)
            for index, code in enumerate(CODES, 1):
                step = f'redeem_{index}_recovery'
                _, after = await action(log, account, client, role_id, step, REDEEM,
                                        {'key': code, 'platformType': 'h5'}, state)
                if (after['red_boxes'] != state['red_boxes'] + 1
                        or after['gold_boxes'] != 1 or after['pets'] != state['pets']):
                    event(log, account, 'unexpected_inventory', step=step, after=after)
                    raise DirectError('recovery_redeem_delta_unverified')
                state = after
                event(log, account, 'action_verified', step=step, after=state)
            await apply(log, account, client, role_id, state, False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account):
        parser.error('expected one explicit account')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        asyncio.run(run(args.account, password, args.receipts))
    except DirectError as exc:
        report('blocked', account=args.account, reason=str(exc))
    except GameError as exc:
        report('blocked', account=args.account, reason=exc.kind, code=exc.code)
    except Exception as exc:
        report('blocked', account=args.account, reason=type(exc).__name__)
    else:
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
