"""Verify either qualifying Hope start with its gift egg preserved."""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

import aiohttp

from hope_direct import (
    DirectError, EXCLUDED_ACCOUNTS, GameError, PublicResolver, game_credentials,
    number, official_gateway, report, web_login,
)
from hope_pack_start import FIRST_GOLD, first_merge_receipt, last, pack_gold_delta, verify_assets
from hope_register import event
from hope_starter import GOLD_IDS, StarterClient, snapshot


async def verify(account: str, password: str, root: Path, *,
                 allow_no_gold: bool = False) -> dict:
    if account in EXCLUDED_ACCOUNTS:
        raise DirectError('account_excluded')
    folder = root / account
    role_id = last(folder / 'direct-first-merge.jsonl').get('role_id')
    first = first_merge_receipt(root, account, role_id, allow_no_gold=allow_no_gold)
    purchase = last(folder / 'direct-328-purchase.jsonl')
    harvest = last(folder / 'direct-328-harvest.jsonl')
    added = pack_gold_delta(folder, first, purchase, harvest)
    if added is None or added < 2:
        raise DirectError('candidate_receipts_not_complete')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=17), trust_env=False) as session:
        region = await official_gateway(session)
        login = await web_login(session, account, password, region)
        token = login.get('roleToken')
        if number(login.get('roleId')) != role_id or not isinstance(token, str):
            raise DirectError('candidate_role_mismatch')
    async with StarterClient(game_credentials(token, 'x')) as client:
        state = await snapshot(client, role_id)
    verify_assets(first, state)
    gold = [pet['petId'] for pet in state['pets'].values() if pet['petId'] in GOLD_IDS]
    receipt_gold = [pet.get('petId') for pet in harvest['after']['pets'].values()
                    if isinstance(pet, dict) and pet.get('color') == 7]
    if (state['gold_boxes'] != 1 or sorted(gold) != sorted(receipt_gold)
            or len(gold) < int(first['stage'] == FIRST_GOLD) + added):
        raise DirectError('candidate_live_inventory_mismatch')
    result = {'account': account, 'role_id': role_id, 'gold_pet_ids': gold,
              'gift_egg_count': 1, 'purchase_count': 1}
    route = 'first_gold' if first['stage'] == FIRST_GOLD else 'no_first_gold'
    metadata = {'route': route, 'pack_added_gold': added}
    file = folder / 'direct-four-gold-candidate.jsonl'
    if file.exists():
        existing = last(file)
        if (existing.get('stage') != 'candidate_verified'
                or any(existing.get(key) != value for key, value in result.items())
                or any(existing.get(key, value if route == 'first_gold' else None) != value
                       for key, value in metadata.items())):
            raise DirectError('candidate_receipt_changed')
        return {**result, **metadata}
    filename_fields = {k: v for k, v in result.items() if k != 'account'}
    with file.open('x', encoding='utf-8') as log:
        event(log, account, 'candidate_verified', **filename_fields, **metadata)
    return {**result, **metadata}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account):
        parser.error('expected explicit account')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        asyncio.run(verify(args.account, password, args.receipts))
    except DirectError as exc:
        report('candidate_blocked', account=args.account, reason=str(exc))
    except GameError as exc:
        report('candidate_blocked', account=args.account, reason=exc.kind, code=exc.code)
    except Exception as exc:
        report('candidate_blocked', account=args.account, reason=type(exc).__name__)
    else:
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
