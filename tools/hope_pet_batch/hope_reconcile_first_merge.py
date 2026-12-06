"""Reconcile one submitted first merge from a read-only role snapshot."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import aiohttp

from hope_direct import DirectError, GameError, PublicResolver, game_credentials, number, official_gateway, report, web_login
from hope_register import event
from hope_starter import StarterClient, account_registered, snapshot, RED_IDS, GOLD_IDS


async def reconcile(account, password, root):
    receipt = root / account / 'direct-first-merge.jsonl'
    original = receipt.read_bytes()
    rows = [json.loads(line) for line in original.splitlines()]
    tail = rows[-1] if rows else {}
    if (tail.get('stage') == 'action_unverified' and len(rows) >= 2
            and rows[-2].get('stage') == 'action_submitted'
            and all(rows[-2].get(key) == tail.get(key) for key in ('account', 'step'))):
        pending = rows[-2]
    else:
        pending = tail
    if (pending.get('stage') != 'action_submitted'
            or pending.get('step') != 'first_merge'
            or pending.get('account') != account
            or rows[0].get('stage') != 'starter_begin'
            or rows[0].get('account') != account):
        raise DirectError('first_merge_receipt_not_pending')
    before = pending.get('before', {})
    pets = before.get('pets', {})
    if (before.get('red_boxes') != 0 or before.get('gold_boxes') != 1
            or len(pets) != 2 or any(p.get('petId') not in RED_IDS for p in pets.values())):
        raise DirectError('first_merge_before_unexpected')
    first = next((p for p in pets.values() if p.get('slot') == 1), None)
    second = next((p for p in pets.values() if p.get('slot') == 2), None)
    if first is None or second is None or first['uId'] == second['uId']:
        raise DirectError('first_merge_pair_unverified')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session)
        login = await web_login(session, account, password, region)
        role_id, token = number(login.get('roleId')), login.get('roleToken')
        if (role_id != rows[0].get('role_id') or not isinstance(token, str)
                or not account_registered(root, account, role_id)):
            raise DirectError('role_binding_unverified')
    async with StarterClient(game_credentials(token, 'x')) as client:
        after = await snapshot(client, role_id)
    result = after['pets'].get(str(first['uId']))
    if (after['red_boxes'] != 0 or after['gold_boxes'] != 1
            or len(after['pets']) != 1 or result is None
            or result.get('slot') != first['slot'] or result.get('locked') != first['locked']
            or result.get('petId') not in RED_IDS | GOLD_IDS
            or str(second['uId']) in after['pets']):
        raise DirectError('first_merge_live_delta_unverified')
    if receipt.read_bytes() != original:
        raise DirectError('first_merge_receipt_changed')
    gold = [result] if result['petId'] in GOLD_IDS else []
    with receipt.open('a', encoding='utf-8') as log:
        event(log, account, 'first_merge_gold' if gold else 'first_merge_no_gold',
              role_id=role_id, gold=gold, after=after, recovered=True,
              reason='submitted_merge_verified_from_live_inventory')
    return bool(gold)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    args = parser.parse_args()
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('password required on stdin')
    try:
        gold = asyncio.run(reconcile(args.account, password, args.receipts))
        report('first_merge_reconciled', account=args.account, gold=gold)
    except (DirectError, GameError) as exc:
        report('first_merge_reconcile_stopped', account=args.account,
               reason=getattr(exc, 'kind', str(exc)))
        return 1
    except Exception as exc:
        report('first_merge_reconcile_stopped', account=args.account,
               reason=type(exc).__name__)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
