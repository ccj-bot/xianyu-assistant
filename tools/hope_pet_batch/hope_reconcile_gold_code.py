"""Reconcile one pending Hope redemption from the role's native CDK record."""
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
    official_gateway, report, web_login,
)
from hope_gold_redeem import CODES, completed_codes
from hope_pack_start import first_merge_receipt, verify_assets
from hope_register import event
from hope_starter import StarterClient, qty, snapshot


# Free codes can grant 20020 before the first purchase; these five boxes are pack-only.
PAID_PACK_BOXES = (20024, 20027, 20025, 20028, 20026)
BRIGHT_EGG = 37013


async def run(account: str, password: str, root: Path, *, allow_no_gold: bool = False,
              require_clean_first_pack: bool = False) -> None:
    folder = root / account
    file = folder / 'direct-gold-codes.jsonl'
    if not file.is_file() or (folder / 'direct-328-purchase.jsonl').exists():
        raise DirectError('redemption_receipt_not_pending')
    rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
    if not rows or rows[0].get('stage') != 'redeem_begin':
        raise DirectError('redemption_receipt_shape')
    role_id = rows[0].get('role_id')
    tail = rows[-1]
    if tail.get('stage') == 'code_unverified':
        if (len(rows) < 2 or rows[-2].get('stage') != 'code_submitted'
                or rows[-2].get('code') != tail.get('code')
                or tail.get('reason') == 'rejected'):
            raise DirectError('pending_code_not_recoverable')
        pending = rows[-2]
    elif tail.get('stage') == 'code_submitted':
        pending = tail
    else:
        raise DirectError('pending_code_not_recoverable')
    code = pending.get('code')
    done = [row.get('code') for row in rows
            if row.get('stage') in ('code_acknowledged', 'code_rejected')]
    if (not isinstance(code, str) or not 0 <= len(done) < len(CODES)
            or tuple(done) != CODES[:len(done)] or code != CODES[len(done)]
            or any(row.get('account') != account for row in rows)):
        raise DirectError('pending_code_order')

    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=17), trust_env=False) as session:
        region = await official_gateway(session)
        login = await web_login(session, account, password, region)
        token = login.get('roleToken')
        if number(login.get('roleId')) != role_id or not isinstance(token, str):
            raise DirectError('role_identity_mismatch')
    first = first_merge_receipt(root, account, role_id, allow_no_gold=allow_no_gold)
    async with StarterClient(game_credentials(token, 'x')) as client:
        raw = await client.request('role_getroleinfo', ROLE_ARGS)
        state = await snapshot(client, role_id)
    role = raw.get('role', raw) if isinstance(raw, dict) else None
    if not isinstance(role, dict) or number(role.get('roleId', role.get('id'))) != role_id:
        raise DirectError('role_readback_mismatch')
    stats = role.get('statistics')
    marker = f'cdk:{code.lower()}_0'
    matches = [value for key, value in stats.items()
               if isinstance(key, str) and key.lower() == marker] if isinstance(stats, dict) else []
    if not matches or any(value != 1 for value in matches):
        raise DirectError('code_claim_not_verified')
    if (type(role.get('coin')) is not int or role['coin'] < 0
            or role.get('platformCoin') != 0 or role.get('rmb') != 0
            or state['gold_boxes'] != 1):
        raise DirectError('gold_assets_or_wallet_changed')
    verify_assets(first, state, before_purchase=True)
    if require_clean_first_pack:
        items = role.get('items')
        original = first.get('after', {})
        before_coin = pending.get('balance', {}).get('coin')
        changed = []
        if not isinstance(items, dict):
            changed.append('items_shape')
        if type(before_coin) is not int or role['coin'] != before_coin:
            changed.append('wallet')
        if state['pets'] != original.get('pets'):
            changed.append('pets')
        if state['red_boxes'] != original.get('red_boxes'):
            changed.append('red_boxes')
        if isinstance(items, dict):
            changed.extend(f'item_{item}' for item in (*PAID_PACK_BOXES, BRIGHT_EGG)
                           if qty(items, item))
        if changed:
            raise DirectError('pending_code_first_pack_assets_changed:' + ','.join(changed))
    if [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()] != rows:
        raise DirectError('redemption_receipt_changed')
    with file.open('a', encoding='utf-8') as log:
        event(log, account, 'code_acknowledged', code=code, reply_keys=[],
              balance={'coin': role['coin'], 'platform_balance': '0.00'},
              red_boxes=state['red_boxes'], gold_boxes=state['gold_boxes'],
              recovered=True, evidence='native_role_cdk_statistic')
    if completed_codes(file, account, role_id) != list(CODES[:len(done) + 1]):
        raise DirectError('recovered_receipt_order')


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
