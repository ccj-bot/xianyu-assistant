"""Process one 328 pack on newly qualified Hope roles."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

from hope_328_buy import PENDING_PURCHASE_STAGES, run as buy
from hope_328_eggs import run as select_eggs
from hope_direct import DirectError, EXCLUDED_ACCOUNTS, GameError, report
from hope_gold_redeem import CODES, run as redeem
from hope_pet_harvest import run as harvest


def stage(file: Path, allowed: set[str]) -> str | None:
    if not file.exists():
        return None
    rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
    last = rows[-1] if rows else {}
    if last.get('stage') not in allowed:
        raise DirectError('existing_receipt_needs_reconciliation')
    return last['stage']


async def process(account: str, password: str, root: Path, *, allow_no_gold: bool = False,
                  web_gate=None) -> None:
    if account in EXCLUDED_ACCOUNTS:
        raise DirectError('account_excluded')
    async def web_action(action, *args, **kwargs):
        if web_gate is None:
            return await action(*args, **kwargs)
        async with web_gate:
            return await action(*args, **kwargs)
    folder = root / account
    codes = folder / 'direct-gold-codes.jsonl'
    if stage(codes, {'redeem_complete', 'code_acknowledged', 'code_rejected',
                     'code_unverified', 'redeem_begin', 'redeem_resumed',
                     'code_submitted'}) != 'redeem_complete':
        await web_action(redeem, account, password, root, CODES,
                         allow_no_gold=allow_no_gold)
    purchase = folder / 'direct-328-purchase.jsonl'
    purchase_stage = stage(purchase, {'purchase_verified'} | PENDING_PURCHASE_STAGES)
    if purchase_stage is None:
        await web_action(buy, account, password, root, 1,
                         allow_no_gold=allow_no_gold)
    elif purchase_stage in PENDING_PURCHASE_STAGES:
        raise DirectError('purchase_pending_needs_review')
    for box in (20027, 20028):
        file = folder / f'direct-328-box-{box}.jsonl'
        if stage(file, {'egg_verified'}) is None:
            await web_action(select_eggs, account, password, root, box, 1,
                             allow_no_gold=allow_no_gold)
    harvest_file = folder / 'direct-328-harvest.jsonl'
    harvest_stage = stage(harvest_file, {'harvest_complete', 'harvest_paused',
                            'action_verified', 'harvest_begin',
                            'action_submitted', 'action_unverified',
                            'action_rejected_no_change'})
    if harvest_stage not in (None, 'harvest_complete'):
        raise DirectError('harvest_pending_needs_review')
    if harvest_stage is None:
        await harvest(account, password, root, 500, 1, allow_no_gold=allow_no_gold)
    if stage(harvest_file, {'harvest_complete', 'harvest_paused'}) != 'harvest_complete':
        raise DirectError('harvest_not_complete')
    with harvest_file.open(encoding='utf8') as log:
        last = json.loads(log.readlines()[-1])
    report('gold_account_once_complete', account=account,
           gold_count=last['after']['gold_count'],
           complimentary_gold_egg_preserved=last['after'].get('gold_boxes') == 1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('accounts', nargs='+')
    parser.add_argument('--receipts', type=Path, required=True)
    args = parser.parse_args()
    if (len(set(args.accounts)) != len(args.accounts)
            or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', account) for account in args.accounts)):
        parser.error('expected unique explicit accounts')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        for account in args.accounts:
            asyncio.run(process(account, password, args.receipts))
    except DirectError as exc:
        report('gold_account_blocked', account=account, reason=str(exc))
    except GameError as exc:
        report('gold_account_blocked', account=account, reason=exc.kind, code=exc.code)
    except Exception as exc:
        report('gold_account_blocked', account=account, reason=type(exc).__name__)
    else:
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
