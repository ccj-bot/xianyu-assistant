"""Reconcile one rejected second red opening using live inventory, then merge once."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

from hope_direct import DirectError, GameError, PublicResolver, game_credentials, number, official_gateway, report, web_login
from hope_pet_rules import check_rules
from hope_register import event
from hope_starter import StarterClient, account_registered, apply, opened_red, snapshot


async def recover(account, password, root):
    receipt = root / account / 'direct-first-merge.jsonl'
    rows = [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines()]
    if (len(rows) < 7 or rows[-1].get('stage') != 'action_unverified'
            or rows[-1].get('step') != 'open_red_2'
            or rows[-1].get('reason') not in ('rejected', 'uncertain')
            or (rows[-1].get('reason') == 'rejected' and rows[-1].get('code') != 1001)
            or rows[-2].get('stage') != 'action_submitted'
            or rows[-2].get('step') != 'open_red_2'
            or rows[-2].get('account') != account):
        raise DirectError('receipt_not_recoverable_red2')
    before = rows[-2]['before']
    prior = rows[-3]
    if (prior.get('stage') != 'action_verified' or prior.get('step') != 'open_red_1'
            or prior.get('after') != before or len(before.get('pets', {})) != 1):
        raise DirectError('prior_open_not_verified')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session)
        version, _ = await check_rules(session)
        login = await web_login(session, account, password, region)
        role_id, token = number(login.get('roleId')), login.get('roleToken')
        if not role_id or not isinstance(token, str) or not account_registered(root, account, role_id):
            raise DirectError('registration_binding_unverified')
        if rows[0].get('role_id') != role_id or rows[0].get('mode') != 'new':
            raise DirectError('starter_binding_unverified')
    async with StarterClient(game_credentials(token, 'x')) as client:
        state = await snapshot(client, role_id)
        uid2 = opened_red(before, state)
        uid1 = next(iter(before['pets']))
        with receipt.open('a', encoding='utf-8') as log:
            event(log, account, 'action_verified', step='open_red_2', after=state,
                  recovered=True, reason='submission_verified_by_inventory',
                  rules_version=version)
            return await apply(log, account, client, role_id, state, False,
                               resumed=[uid1, uid2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    args = parser.parse_args()
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('password required on stdin')
    try:
        result = asyncio.run(recover(args.account, password, args.receipts))
        report('red2_recovery_complete', account=args.account, gold=result)
    except (DirectError, GameError) as exc:
        report('red2_recovery_stopped', account=args.account,
               reason=getattr(exc, 'kind', str(exc)))
        return 1
    except Exception as exc:
        report('red2_recovery_stopped', account=args.account, reason=type(exc).__name__)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
