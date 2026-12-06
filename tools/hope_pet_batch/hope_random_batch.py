"""Run one resumable Hope batch and split its first-pack routes."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from hope_batch_report import routes_for_plan, save_atomic, summarize
from hope_candidate_verify import verify as verify_candidate
from hope_direct import (
    BLOCKED_LOGIN_ACCOUNTS, DirectError, GameError, PublicResolver, game_snapshot,
    number, official_gateway, report, web_login,
)
from hope_gold_once import process as buy_once
from hope_pack_start import FIRST_GOLD, FIRST_NO_GOLD, pack_gold_delta
from hope_reconcile_gold_code import run as reconcile_code
from hope_recover_first_code import run as recover_first_code
from hope_register import event, register
from hope_register_retry import run as retry_signup
from hope_starter import run as first_merge

LEGACY_PREFIXES = ('hope0',)
MIXED_PREFIXES = ('a', 'b')
PARALLEL_PREFIXES = ('a0', 'b0')
SIGNUP_COOLDOWN_SECONDS = 180


def last(file: Path) -> dict:
    if not file.is_file():
        return {}
    rows = file.read_text(encoding='utf-8').splitlines()
    return json.loads(rows[-1]) if rows else {}


def keep_quota(count: int, divisor: int, offset: int) -> int:
    return (offset + count) // divisor - offset // divisor


def new_name(prefix, reserved):
    suffixes = range(100000, 1000000) if prefix in MIXED_PREFIXES else range(10000, 100000)
    for _ in range(1000):
        name = prefix + str(suffixes.start + secrets.randbelow(len(suffixes)))
        if name not in reserved:
            return name
    raise DirectError('random_account_pool_exhausted')


def reserved_names(receipts, batch_root):
    names = {path.name for path in receipts.iterdir() if path.is_dir()}
    names.update(BLOCKED_LOGIN_ACCOUNTS)
    previous = batch_root / 'reserved-accounts.json'
    if previous.exists():
        value = json.loads(previous.read_text(encoding='utf-8-sig'))
        if not isinstance(value, list) or any(not isinstance(name, str) for name in value):
            raise DirectError('invalid_reserved_accounts')
        names.update(value)
    for manifest in batch_root.glob('*/manifest.json'):
        names.update(json.loads(manifest.read_text(encoding='utf-8'))['accounts'])
    return names


def split_gold(gold: list[str], no_gold: list[str], no_gold_limit: int, *,
               keep_divisor: int = 2, gold_offset: int = 0) -> dict:
    shuffled = gold.copy()
    random = secrets.SystemRandom()
    random.shuffle(shuffled)
    keep_count = keep_quota(len(gold), keep_divisor, gold_offset)
    return {'keep': shuffled[:keep_count],
            'buy': shuffled[keep_count:],
            'buy_without_gold': random.sample(no_gold, min(no_gold_limit, len(no_gold))),
            'created_at': datetime.now(timezone.utc).isoformat()}


def manifest_for(batch_id: str, size: int, receipts: Path, batch_root: Path,
                 no_gold_limit: int, *, prefixes: tuple[str, ...] = LEGACY_PREFIXES,
                 keep_divisor: int = 2, gold_offset: int = 0,
                 allow_legacy: bool = False) -> tuple[Path, dict]:
    if (prefixes not in (LEGACY_PREFIXES, MIXED_PREFIXES, PARALLEL_PREFIXES)
            and (len(prefixes) != 1
                 or not re.fullmatch(r'[A-Za-z][A-Za-z0-9]{0,8}', prefixes[0]))):
        raise DirectError('unsupported_account_prefixes')
    pattern = {LEGACY_PREFIXES: r'hope0[1-9][0-9]{4}',
               MIXED_PREFIXES: r'[ab][1-9][0-9]{5}',
               PARALLEL_PREFIXES: r'[ab]0[1-9][0-9]{4}'}.get(
                   prefixes, re.escape(prefixes[0]) + r'[1-9][0-9]{4}')
    folder = batch_root / batch_id
    manifest_file = folder / 'manifest.json'
    if manifest_file.is_file():
        manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
        routing = (manifest.get('no_gold_limit', 0), manifest.get('keep_divisor', 2),
                   manifest.get('gold_offset', 0))
        valid_routing = routing == (no_gold_limit, keep_divisor, gold_offset) or (
            allow_legacy and routing == (3, 2, 0))
        if (manifest.get('batch_id') != batch_id or manifest.get('size') != size
                or not valid_routing
                or tuple(manifest.get('prefixes', LEGACY_PREFIXES)) != prefixes
                or len(manifest.get('accounts', [])) != size
                or len(set(manifest['accounts'])) != size
                or any(not isinstance(name, str) or not re.fullmatch(pattern, name)
                       or name in BLOCKED_LOGIN_ACCOUNTS for name in manifest['accounts'])):
            raise DirectError('batch_manifest_mismatch')
        if allow_legacy and routing == (3, 2, 0) and not (folder / 'plan.json').exists():
            manifest.update(schema_version=4, no_gold_limit=no_gold_limit,
                            keep_divisor=keep_divisor, gold_offset=gold_offset)
            save_atomic(manifest_file, manifest)
        return folder, manifest
    reserved = reserved_names(receipts, batch_root)
    accounts = []
    for i in range(size):
        name = new_name(prefixes[i % len(prefixes)], reserved)
        reserved.add(name)
        accounts.append(name)
    manifest = {'schema_version': 3, 'batch_id': batch_id, 'size': size,
                'created_at': datetime.now(timezone.utc).isoformat(),
                'accounts': accounts, 'prefixes': list(prefixes),
                'no_gold_limit': no_gold_limit}
    if keep_divisor != 2:
        manifest.update(schema_version=4, keep_divisor=keep_divisor, gold_offset=gold_offset)
    save_atomic(manifest_file, manifest)
    return folder, manifest


def name_was_taken(account, receipts):
    home = receipts / account
    registration = home / 'direct-register.jsonl'
    if ((home / 'direct-register-retry.jsonl').exists()
            or (home / 'direct-first-merge.jsonl').exists() or not registration.is_file()):
        return False
    rows = [json.loads(line) for line in registration.read_text(encoding='utf-8').splitlines()]
    return (len(rows) == 2 and all(r.get('account') == account for r in rows)
            and rows[0].get('stage') == 'register_submitted'
            and rows[1].get('stage') == 'register_rejected'
            and rows[1].get('reason') == 'account_already_exists' and rows[1].get('attempt') == 1)


def replace_taken_name(manifest, folder, receipts, index, account):
    file = folder / 'manifest.json'
    accounts = manifest['accounts']
    changes = manifest.get('name_collisions', [])
    prefixes = tuple(manifest.get('prefixes', ()))
    if (manifest.get('keep_divisor') != 4 or prefixes not in (PARALLEL_PREFIXES, MIXED_PREFIXES)
            or (folder / 'plan.json').exists() or accounts[index] != account
            or not name_was_taken(account, receipts)
            or manifest != json.loads(file.read_text(encoding='utf-8'))):
        raise DirectError('account_collision_receipt_needs_review')
    slot = index + 1
    if sum(c['slot'] == slot for c in changes) >= 3:
        raise DirectError('account_collision_limit')
    reserved = reserved_names(receipts, folder.parent)
    replacement = new_name(prefixes[index % len(prefixes)], reserved)
    new_accounts = accounts.copy()
    new_accounts[index] = replacement
    updated = {**manifest, 'accounts': new_accounts, 'name_collisions': [*changes, {
        'slot': slot, 'account': account, 'replacement': replacement,
        'at': datetime.now(timezone.utc).isoformat(),
    }]}
    save_atomic(file, updated)
    accounts[index] = replacement
    manifest['name_collisions'] = updated['name_collisions']
    report('batch_replaced_taken_name', batch_id=manifest['batch_id'], slot=slot,
           account=account, replacement=replacement)
    return replacement


async def recover_registered(account: str, password: str, receipts: Path, *, retry=False) -> None:
    filename = 'direct-register-retry.jsonl' if retry else 'direct-register.jsonl'
    file = receipts / account / filename
    rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
    if not rows or rows[-1].get('stage') != 'registered':
        raise DirectError('registration_role_needs_review')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session)
        for attempt in range(3):
            try:
                login = await web_login(session, account, password, region)
                break
            except DirectError as exc:
                if str(exc) != 'web_login_rejected' or attempt == 2:
                    raise
                await asyncio.sleep(2 * (attempt + 1))
        role_id, token = number(login.get('roleId')), login.get('roleToken')
        if not role_id or not isinstance(token, str):
            raise DirectError('registered_role_not_verified')
        await game_snapshot(role_id, token, 'x')
    if [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()] != rows:
        raise DirectError('registration_receipt_changed')
    with file.open('a', encoding='utf-8') as log:
        event(log, account, 'role_verified', role_id=role_id, recovered=True,
              evidence='read_only_login_and_role_snapshot')


async def onboard(account: str, password: str, invite: str, receipts: Path) -> dict:
    folder = receipts / account
    first_file = folder / 'direct-first-merge.jsonl'
    first = last(first_file)
    if first:
        if first.get('account') != account:
            raise DirectError('first_merge_receipt_needs_review')
        if (first.get('stage') == 'action_unverified' and first.get('step') == 'redeem_1'
                and first.get('reason') == 'rejected' and first.get('code') == 1001):
            await recover_first_code(account, password, receipts)
            first = last(first_file)
        if first.get('account') != account or first.get('stage') not in (FIRST_GOLD, FIRST_NO_GOLD):
            raise DirectError('first_merge_receipt_needs_review')
        return first
    register_file = folder / 'direct-register.jsonl'
    retry_file = folder / 'direct-register-retry.jsonl'
    registered_role = None
    if not register_file.exists() and not retry_file.exists():
        try:
            registered_role = await register(account, password, invite, receipts, retry_rejected=False)
        except DirectError as exc:
            stage = last(register_file)
            if stage.get('stage') == 'registered':
                await recover_registered(account, password, receipts)
            else:
                raise exc
    elif last(register_file).get('stage') == 'registered':
        await recover_registered(account, password, receipts)
    elif last(retry_file).get('stage') == 'registered':
        await recover_registered(account, password, receipts, retry=True)
    if last(retry_file).get('stage') != 'role_verified' and last(register_file).get('stage') != 'role_verified':
        raise DirectError('registration_receipt_needs_review')
    for attempt in range(3):
        try:
            await first_merge(account, password, receipts, 'new', registered_role=registered_role)
            break
        except GameError as exc:
            stage = last(first_file)
            if (exc.kind == 'rejected' and exc.code == 1001
                    and stage.get('stage') == 'action_unverified'
                    and stage.get('step') == 'redeem_1'):
                await recover_first_code(account, password, receipts)
                break
            if exc.kind == 'authentication' and not first_file.exists() and attempt < 2:
                registered_role = None
                await asyncio.sleep(3 * (attempt + 1))
                continue
            raise
    first = last(first_file)
    if first.get('account') != account or first.get('stage') not in (
            'first_merge_gold', 'first_merge_no_gold'):
        raise DirectError('first_merge_terminal_missing')
    return first


async def onboard_with_signup_recovery(account, password, invite, receipts, report_wait=None):
    try:
        return await onboard(account, password, invite, receipts)
    except DirectError as exc:
        if str(exc) not in ('signup_rejected', 'registration_receipt_needs_review'):
            raise
        folder = receipts / account
        attempt = last(folder / 'direct-register.jsonl')
        if (attempt.get('account') != account or attempt.get('stage') != 'register_rejected'
                or attempt.get('reason') != 'signup_rejected' or attempt.get('attempt') != 1
                or (folder / 'direct-register-retry.jsonl').exists()
                or (folder / 'direct-first-merge.jsonl').exists()):
            raise
    submitted = datetime.fromisoformat(attempt['at'])
    delay = max(0, SIGNUP_COOLDOWN_SECONDS - (datetime.now(timezone.utc) - submitted).total_seconds())
    report('signup_retry_wait', account=account, retry_in_seconds=round(delay, 1))
    if report_wait is not None:
        report_wait(delay)
    if delay:
        await asyncio.sleep(delay)
    await retry_signup(account, password, invite, receipts)
    first = await onboard(account, password, invite, receipts)
    if report_wait is not None:
        report_wait(None)
    return first


async def finish_buy(account: str, password: str, receipts: Path, *,
                     allow_no_gold: bool) -> dict:
    for attempt in range(2):
        try:
            await buy_once(account, password, receipts, allow_no_gold=allow_no_gold)
            return last(receipts / account / 'direct-328-harvest.jsonl')
        except (DirectError, GameError) as exc:
            folder = receipts / account
            code = last(folder / 'direct-gold-codes.jsonl')
            purchase = folder / 'direct-328-purchase.jsonl'
            if (code.get('stage') in ('code_submitted', 'code_unverified')
                    and not purchase.exists() and attempt == 0):
                await reconcile_code(account, password, receipts, allow_no_gold=allow_no_gold)
                continue
            if (str(exc) == 'pay_page_shape' and not purchase.exists()
                    and attempt == 0):
                await asyncio.sleep(3)
                continue
            raise
    raise DirectError('first_buy_not_completed')


def write_summary(folder: Path, manifest: dict, receipts: Path) -> None:
    plan_file = folder / 'plan.json'
    plan = json.loads(plan_file.read_text(encoding='utf-8')) if plan_file.is_file() else {}
    routes = routes_for_plan(plan)
    batch, rows = summarize(manifest['batch_id'], '随机号', manifest['accounts'],
                            routes, receipts, manifest['created_at'])
    save_atomic(folder / 'summary.json', {'batch': batch, 'accounts': rows})


async def run_batch(manifest: dict, folder: Path, password: str | Callable[[str], str],
                    invite: str, receipts: Path, spacing: float, *,
                    stop_on_target: bool = True, on_progress=None,
                    quarter_campaign: bool = False, on_signup_wait=None) -> None:
    accounts = manifest['accounts']
    password_for = password if callable(password) else lambda name: password
    first = {}
    for index, account in enumerate(accounts, 1):
        while True:
            if account in BLOCKED_LOGIN_ACCOUNTS:
                raise DirectError('account_excluded')
            if quarter_campaign and name_was_taken(account, receipts):
                account = replace_taken_name(manifest, folder, receipts, index - 1, account)
                continue
            was_done = last(receipts / account / 'direct-first-merge.jsonl').get('stage') in (
                FIRST_GOLD, FIRST_NO_GOLD)
            try:
                if quarter_campaign:
                    first[account] = await onboard_with_signup_recovery(
                        account, password_for(account), invite, receipts, on_signup_wait)
                else:
                    first[account] = await onboard(account, password_for(account), invite, receipts)
            except DirectError as exc:
                if quarter_campaign and str(exc) == 'account_already_exists' and name_was_taken(account, receipts):
                    continue
                raise
            break
        if index % 25 == 0 or index == len(accounts):
            report('random_batch_onboard_progress', batch_id=manifest['batch_id'],
                   complete=index, total=len(accounts))
            if on_progress:
                on_progress(folder, manifest)
        if spacing and not was_done:
            await asyncio.sleep(spacing)
    gold = [name for name in accounts if first[name]['stage'] == FIRST_GOLD]
    no_gold = [name for name in accounts if first[name]['stage'] == FIRST_NO_GOLD]
    no_gold_limit = manifest.get('no_gold_limit', 0)
    divisor = manifest.get('keep_divisor', 2)
    offset = manifest.get('gold_offset', 0)
    plan_file = folder / 'plan.json'
    if plan_file.is_file():
        plan = json.loads(plan_file.read_text(encoding='utf-8'))
        keep, buy, trial = plan.get('keep', []), plan.get('buy', []), plan.get('buy_without_gold', [])
        expected_trials = 0 if plan.get('gold_only_cutover') else min(len(no_gold), no_gold_limit)
        if (not all(isinstance(x, list) for x in (keep, buy, trial))
                or set(keep + buy) != set(gold) or len(keep + buy) != len(gold)
                or len(keep) != keep_quota(len(gold), divisor, offset)
                or len(set(trial)) != expected_trials
                or len(trial) != len(set(trial)) or not set(trial).issubset(no_gold)):
            raise DirectError('batch_plan_mismatch')
    else:
        plan = split_gold(gold, no_gold, no_gold_limit, keep_divisor=divisor, gold_offset=offset)
        save_atomic(plan_file, plan)
    if quarter_campaign and plan.get('buy_without_gold'):
        plan['retired_trials'] = plan['buy_without_gold']
        plan['buy_without_gold'] = []
        plan['gold_only_cutover'] = True
        save_atomic(plan_file, plan)
    deferred = set()
    for key in ('deferred_codes', 'deferred_purchases'):
        names = plan.get(key, [])
        if (not isinstance(names, list) or len(set(names)) != len(names)
                or not set(names).issubset(plan['buy']) or not deferred.isdisjoint(names)):
            raise DirectError('batch_deferred_accounts_mismatch')
        deferred.update(names)
    trials = plan.get('buy_without_gold', [])
    report('random_batch_split', batch_id=manifest['batch_id'],
           first_gold=len(gold), keep=len(plan['keep']), buy=len(plan['buy']),
           buy_without_gold=len(trials))
    write_summary(folder, manifest, receipts)
    for account in plan['buy'] + trials:
        if account in deferred:
            continue
        is_trial = account in trials
        try:
            harvest = await finish_buy(account, password_for(account), receipts, allow_no_gold=is_trial)
        except DirectError as exc:
            if not quarter_campaign or is_trial:
                raise
            reason = str(exc)
            purchase_stage = last(receipts / account / 'direct-328-purchase.jsonl').get('stage')
            if reason == 'code_claim_not_verified':
                key = 'deferred_codes'
            elif (reason in ('purchase_claim_not_verified', 'purchase_unconfirmed_check_receipt', 'purchase_readback_needs_review',
                             'existing_receipt_needs_reconciliation')
                  and purchase_stage in ('purchase_submitted', 'purchase_unconfirmed',
                                         'purchase_acknowledged', 'purchase_readback')):
                key = 'deferred_purchases'
            else:
                raise
            deferred.add(account)
            plan.setdefault(key, []).append(account)
            save_atomic(plan_file, plan)
            report('random_batch_account_deferred', account=account, reason=reason, queue=key)
            continue
        if harvest.get('stage') != 'harvest_complete':
            raise DirectError('harvest_terminal_missing')
        pack_dir = receipts / account
        added = pack_gold_delta(pack_dir, first[account], last(pack_dir / 'direct-328-purchase.jsonl'),
                                harvest)
        if added is None:
            raise DirectError('unverified_first_pack_gold_delta')
        report('random_batch_buy_complete', account=account, gold_added=added,
               first_merge_gold=not is_trial)
        write_summary(folder, manifest, receipts)
        if added >= 2:
            verified = await verify_candidate(account, password_for(account), receipts,
                                              allow_no_gold=is_trial)
            report('hope_start_target', account=account, role_id=verified['role_id'],
                   route=verified['route'], synthesized_gold=verified['gold_pet_ids'],
                   complimentary_gold_egg_preserved=True)
            if stop_on_target:
                return
        if on_progress and (index % 5 == 0 or index == len(accounts)):
            on_progress(folder, manifest)
    report('random_batch_complete', batch_id=manifest['batch_id'],
           accounts=len(accounts), first_gold=len(gold),
           kept=len(plan['keep']), bought=len(plan['buy']) + len(trials) - len(deferred),
           deferred_codes=len(plan.get('deferred_codes', [])),
           deferred_purchases=len(plan.get('deferred_purchases', [])))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch-id', required=True)
    parser.add_argument('--prefix', default=LEGACY_PREFIXES[0],
                        help='account prefix; keep personal prefixes in local commands')
    parser.add_argument('--size', type=int, default=100)
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--batch-root', type=Path, required=True)
    parser.add_argument('--spacing-seconds', type=float, default=2.3)
    parser.add_argument('--no-gold-limit', type=int, default=500,
                        help='maximum first-merge no-gold accounts to try once')
    args = parser.parse_args()
    if (not re.fullmatch(r'[A-Za-z0-9_-]{4,60}', args.batch_id)
            or not 1 <= args.size <= 500 or not 0 <= args.spacing_seconds <= 10
            or not 0 <= args.no_gold_limit <= 500):
        parser.error('invalid batch identifier, size or spacing')
    password = sys.stdin.readline().rstrip('\r\n')
    invite = sys.stdin.readline().strip()
    if not 6 <= len(password) <= 128 or not 1 <= len(invite) <= 128:
        parser.error('expected password and invitation code on stdin')
    folder = None
    manifest = None
    try:
        folder, manifest = manifest_for(args.batch_id, args.size,
                                        args.receipts, args.batch_root, args.no_gold_limit,
                                        prefixes=(args.prefix,))
        asyncio.run(run_batch(manifest, folder, password, invite,
                              args.receipts, args.spacing_seconds))
    except DirectError as exc:
        report('random_batch_blocked', batch_id=args.batch_id, reason=str(exc))
    except GameError as exc:
        report('random_batch_blocked', batch_id=args.batch_id,
               reason=exc.kind, code=exc.code)
    except Exception as exc:
        report('random_batch_blocked', batch_id=args.batch_id,
               reason=type(exc).__name__)
    else:
        return 0
    finally:
        if folder is not None and manifest is not None:
            try:
                write_summary(folder, manifest, args.receipts)
            except Exception as exc:
                report('random_batch_summary_failed', batch_id=args.batch_id,
                       reason=type(exc).__name__)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
