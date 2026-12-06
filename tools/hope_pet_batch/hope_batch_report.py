"""Export receipt-backed Hope batch results without account credentials."""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from hope_direct import EXCLUDED_ACCOUNTS, SOLD_ACCOUNTS, require_private_retirements
from hope_pack_start import FIRST_GOLD, FIRST_NO_GOLD, last, pack_gold_delta
PET_NAMES = {701: '黄金章鱼', 702: '赤兔马', 703: '玄翎鹤', 704: '食梦貘'}
KEEP, BUY, TRIAL = '保留首金', '首次328', '未出金试328'
RETIRED_TRIAL, DEFERRED_CODE = '旧试包停止', '兑换待核'
DEFERRED_PURCHASE = '首包购买待核'
TARGET_STATUSES = frozenset({'四金候选', '同等目标'})


def routes_for_plan(plan: dict) -> dict:
    routes = {name: KEEP for name in plan.get('keep', [])}
    routes.update({name: BUY for name in plan.get('buy', [])})
    routes.update({name: TRIAL for name in plan.get('buy_without_gold', [])})
    routes.update({name: RETIRED_TRIAL for name in plan.get('retired_trials', [])})
    routes.update({name: DEFERRED_CODE for name in plan.get('deferred_codes', [])})
    routes.update({name: DEFERRED_PURCHASE for name in plan.get('deferred_purchases', [])})
    return routes


def account_row(account: str, batch_id: str, route: str, root: Path) -> dict:
    folder = root / account
    register = last(folder / 'direct-register-retry.jsonl')
    if register.get('stage') != 'role_verified':
        register = last(folder / 'direct-register.jsonl')
    first = last(folder / 'direct-first-merge.jsonl')
    buy = last(folder / 'direct-328-purchase.jsonl')
    harvest = last(folder / 'direct-328-harvest.jsonl')
    candidate = last(folder / 'direct-four-gold-candidate.jsonl')
    first_gold = first.get('stage') == FIRST_GOLD
    first_no_gold = first.get('stage') == FIRST_NO_GOLD
    first_pet = (first.get('gold') or [{}])[0].get('petId') if first_gold else None
    buy_done = buy.get('stage') == 'purchase_verified'
    harvest_done = harvest.get('stage') == 'harvest_complete'
    if first_no_gold and route != RETIRED_TRIAL:
        route = TRIAL if route == TRIAL or buy_done else '未进礼包'
    if first_gold and buy_done:
        route = BUY
    added = pack_gold_delta(folder, first, buy, harvest) if harvest_done else None
    if added is not None:
        pets = harvest.get('after', {}).get('pets', {})
        gold_ids = [p.get('petId') for p in pets.values()
                    if isinstance(p, dict) and p.get('color') == 7]
        gold_total = int(first_gold) + added
    elif first_gold and route == KEEP:
        gold_ids = [first_pet]
        gold_total = 1
    else:
        gold_ids = []
        gold_total = None
    candidate_route = 'first_gold' if first_gold else 'no_first_gold'
    verified = (candidate.get('stage') == 'candidate_verified'
                and candidate.get('account') == account
                and candidate.get('role_id') == first.get('role_id')
                and candidate.get('gift_egg_count') == 1 and candidate.get('purchase_count') == 1
                and candidate.get('route', 'first_gold') == candidate_route
                and sorted(candidate.get('gold_pet_ids', [])) == sorted(gold_ids)
                and candidate.get('pack_added_gold', len(gold_ids) - int(first_gold)) == added)
    if added is not None:
        if added >= 2:
            status = ('四金候选' if first_gold else '同等目标') if verified else '候选待核'
        else:
            status = '首包完成'
    elif harvest_done:
        status = '首包回执待核'
    elif route in (RETIRED_TRIAL, DEFERRED_CODE, DEFERRED_PURCHASE):
        status = route
    elif route == TRIAL:
        status = '首包待完成'
    elif first_no_gold:
        status = '首合未出金'
    elif first_gold and route == KEEP:
        status = KEEP
    elif first_gold:
        status = '首包待完成' if route == BUY else '待分配'
    elif register.get('stage') == 'role_verified':
        status = '待首合'
    elif folder.is_dir():
        status = '待核对'
    else:
        status = '待注册'
    return {
        'batch_id': batch_id, 'account': account,
        'role_id': first.get('role_id') or register.get('role_id'),
        'first_merge': '出金' if first_gold else '未出金' if first_no_gold else '待核',
        'first_pet_id': first_pet, 'first_pet_name': PET_NAMES.get(first_pet),
        'route': route,
        'purchase_count': buy.get('after', {}).get('buy_count') if buy_done else 0,
        'pack_added_gold': added, 'synthesized_gold_count': gold_total,
        'gold_pet_ids': gold_ids, 'gold_pet_names': [PET_NAMES.get(x, str(x)) for x in gold_ids],
        'gift_egg_at_first_merge': first.get('after', {}).get('gold_boxes'),
        'gift_egg_verified': (candidate.get('gift_egg_count') if verified
                              else harvest.get('after', {}).get('gold_boxes') if added is not None
                              else None),
        'status': status, 'evidence_dir': str(folder),
    }


def summarize(batch_id: str, kind: str, accounts: list[str], routes: dict[str, str],
              root: Path, created_at: str | None = None) -> tuple[dict, list[dict]]:
    rows = [account_row(account, batch_id, routes.get(account, '待分配'), root)
            for account in accounts if account not in EXCLUDED_ACCOUNTS]
    completed = sum(row['first_merge'] in ('出金', '未出金') for row in rows)
    first_gold = sum(row['first_merge'] == '出金' for row in rows)
    bought = sum(row['purchase_count'] == 1 for row in rows)
    target = [row['account'] for row in rows if row['status'] in TARGET_STATUSES]
    record = {
        'batch_id': batch_id, 'kind': kind, 'created_at': created_at,
        'planned_accounts': len(accounts),
        'active_accounts': sum(row['role_id'] is not None for row in rows),
        'first_merge_complete': completed, 'first_gold_accounts': first_gold,
        'kept_first_gold': sum(row['status'] == '保留首金' for row in rows),
        'first_328_complete': sum(row['pack_added_gold'] is not None for row in rows),
        'no_first_gold_328_complete': sum(row['route'] in (TRIAL, RETIRED_TRIAL) and row['pack_added_gold'] is not None
                                          for row in rows),
        'first_328_purchased': bought,
        'redemptions_pending': sum(row['status'] == DEFERRED_CODE for row in rows),
        'purchases_pending': sum(row['status'] == DEFERRED_PURCHASE for row in rows),
        'pack_added_one_gold': sum(row['pack_added_gold'] == 1 for row in rows),
        'pack_added_two_or_more': sum(
            row['pack_added_gold'] is not None and row['pack_added_gold'] >= 2
            for row in rows),
        'target_accounts': target,
        'status': ('命中目标' if target else '批次完成' if completed == len(rows)
                   and all(row['status'] not in ('首包待完成', '待分配', '首包回执待核', '候选待核')
                           for row in rows)
                   else '处理中'),
    }
    return record, rows


def collect(receipts: Path, batch_root: Path) -> dict:
    require_private_retirements()
    batches, rows = [], []
    covered = set()
    if batch_root.is_dir():
        for folder in sorted(batch_root.iterdir()):
            manifest_file = folder / 'manifest.json'
            if not manifest_file.is_file():
                continue
            manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
            accounts = manifest['accounts']
            covered.update(accounts)
            plan_file = folder / 'plan.json'
            plan = json.loads(plan_file.read_text(encoding='utf-8')) if plan_file.is_file() else {}
            routes = routes_for_plan(plan)
            batch, detail = summarize(manifest['batch_id'], '随机号', accounts,
                                      routes, receipts, manifest.get('created_at'))
            batches.append(batch)
            rows.extend(detail)
    if receipts.is_dir():
        unbatched = sorted(folder.name for folder in receipts.iterdir()
                           if folder.is_dir() and folder.name not in covered
                           and folder.name not in EXCLUDED_ACCOUNTS)
        if unbatched:
            routes = {name: '单号' for name in unbatched}
            batch, detail = summarize('unbatched', '单号', unbatched,
                                      routes, receipts)
            batches.insert(0, batch)
            rows = detail + rows
    return {'schema_version': 1,
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'sold_account_count': len(SOLD_ACCOUNTS),
            'batches': batches, 'accounts': rows}


def save_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    with tmp.open('w', encoding='utf-8') as file:
        json.dump(data, file, ensure_ascii=False, separators=(',', ':'))
        file.flush()
        os.fsync(file.fileno())
    for delay in (0.1, 0.3, 0.8, 2, 4, 0):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32, 33) or not delay:
                raise
            time.sleep(delay)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--batch-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    data = collect(args.receipts, args.batch_root)
    save_atomic(args.output, data)
    print(json.dumps({'stage': 'report_exported', 'batches': len(data['batches']),
                      'accounts': len(data['accounts']), 'output': str(args.output)}),
          flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
