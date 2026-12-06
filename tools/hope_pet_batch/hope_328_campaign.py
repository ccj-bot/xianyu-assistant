"""Spend only redeemed Hope coins on verified gold accounts, then merge eggs."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

from hope_328_buy import purchase_file, run as buy
from hope_328_eggs import run as select_eggs
from hope_direct import DirectError, GameError, report
from hope_pet_harvest import run as harvest


def final_event(file: Path, allowed: set[str]) -> dict | None:
    if not file.exists():
        return None
    rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
    last = rows[-1] if rows else {}
    if last.get('stage') not in allowed:
        raise DirectError('existing_receipt_needs_reconciliation')
    return last


async def run(account: str, password: str, receipts: Path, start_round: int, end_round: int) -> None:
    folder = receipts / account
    for round_number in range(start_round, end_round + 1):
        purchase = purchase_file(receipts, account, round_number)
        if final_event(purchase, {'purchase_verified'}) is None:
            await buy(account, password, receipts, round_number)
        for box in (20027, 20028):
            file = folder / f'direct-328-box-{box}-r{round_number}.jsonl'
            if final_event(file, {'egg_verified'}) is None:
                await select_eggs(account, password, receipts, box, round_number)
        file = folder / f'direct-328-harvest-r{round_number}.jsonl'
        completed = final_event(file, {'harvest_complete', 'harvest_paused',
                                       'action_verified', 'harvest_begin'})
        if completed is None or completed['stage'] != 'harvest_complete':
            await harvest(account, password, receipts, 500, round_number)
            completed = final_event(file, {'harvest_complete'})
        state = completed['after']
        report('campaign_round_complete', account=account, round=round_number,
               gold_count=state['gold_count'], eggs_left=state['eggs'])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('accounts', nargs='+')
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--start-round', type=int, default=2)
    parser.add_argument('--end-round', type=int, default=4)
    args = parser.parse_args()
    if (not 2 <= args.start_round <= args.end_round <= 4
            or len(set(args.accounts)) != len(args.accounts)
            or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', account) for account in args.accounts)):
        parser.error('invalid campaign range or accounts')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        for account in args.accounts:
            asyncio.run(run(account, password, args.receipts,
                            args.start_round, args.end_round))
    except DirectError as exc:
        report('campaign_blocked', account=account, reason=str(exc))
    except GameError as exc:
        report('campaign_blocked', account=account, reason=exc.kind, code=exc.code)
    except Exception as exc:
        report('campaign_blocked', account=account, reason=type(exc).__name__)
    else:
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
