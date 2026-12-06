"""Read a Hope role or run its two red egg opening and first merge."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import aiohttp

from hope_direct import (
    DirectError, EXCLUDED_ACCOUNTS, GameError, HopeRoleClient, ORIGIN, PublicResolver, ROLE_ARGS,
    game_credentials, number, official_gateway, report, response, web_login,
)
from hope_register import RegisteredRole, event, register
from hope_pet_rules import check_rules

REDEEM = 'system_claimcdkreward'
OPEN = 'item_openpack'
MERGE = 'pet_merge'
RED_BOX, GOLD_BOX = 39001, 37022
CODES = ('xwxy999', '我给你补个蛋')
RED_IDS = frozenset((601, 602, 603, 604))
GOLD_IDS = frozenset((701, 702, 703, 704))


class StarterClient(HopeRoleClient):
    allowed_commands = HopeRoleClient.allowed_commands | {REDEEM, OPEN, MERGE}


def qty(items, item):
    entry = items.get(str(item), items.get(item))
    if entry is None:
        return 0
    if not isinstance(entry, dict) or not re.fullmatch(r'[0-9]+', str(entry.get('quantity'))):
        raise DirectError('item_quantity_unverified')
    return number(entry['quantity'])


async def snapshot(client, role_id):
    data = await client.request('role_getroleinfo', ROLE_ARGS)
    return snapshot_from_role(data, role_id)


def snapshot_from_role(data, role_id):
    role = data.get('role', data) if isinstance(data, dict) else None
    if not isinstance(role, dict) or number(role.get('roleId', role.get('id'))) != role_id:
        raise DirectError('unexpected_role')
    items, pet_data = role.get('items'), role.get('petData')
    if not isinstance(items, dict) or not isinstance(pet_data, dict):
        raise DirectError('role_inventory_unavailable')
    slots = pet_data.get('pets')
    if not isinstance(slots, dict):
        raise DirectError('pet_slots_unavailable')
    pets = {}
    for key, pet in slots.items():
        if pet is None or type(pet) is int and pet == 0:
            continue
        if not isinstance(pet, dict):
            raise DirectError('invalid_pet_slot_' + type(pet).__name__)
        pet_id = number(pet.get('petId'))
        if not pet_id:
            continue
        uid = pet.get('uId')
        if (type(uid) not in (int, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', str(uid))
                or str(uid) in ('0', '-1') or str(uid) in pets
                or not re.fullmatch(r'-?[0-9]+', str(key))):
            raise DirectError('pet_slot_identity_unverified')
        pets[str(uid)] = {'uId': uid, 'petId': pet_id, 'slot': int(key),
                          'locked': bool(pet.get('isLocked'))}
    return {'red_boxes': qty(items, RED_BOX), 'gold_boxes': qty(items, GOLD_BOX), 'pets': pets}


def account_registered(root, account, role_id):
    for name in ('direct-register.jsonl', 'direct-register-retry.jsonl'):
        receipt = root / account / name
        if not receipt.is_file():
            continue
        events = [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines()]
        if (any(row.get('stage') == 'registered' and row.get('account') == account for row in events)
                and any(row.get('stage') == 'role_verified' and row.get('account') == account
                        and row.get('role_id') == role_id for row in events)):
            return True
    return False


async def action(file, account, client, role_id, step, command, args, before):
    event(file, account, 'action_submitted', step=step, before=before)
    try:
        reply = await client.request(command, args)
        return reply, await snapshot(client, role_id)
    except GameError as exc:
        event(file, account, 'action_unverified', step=step, reason=exc.kind, code=exc.code)
        raise


def opened_red(before, after):
    new = set(after['pets']) - set(before['pets'])
    if (len(new) != 1 or after['red_boxes'] != before['red_boxes'] - 1
            or after['gold_boxes'] != before['gold_boxes']
            or any(after['pets'].get(uid) != pet for uid, pet in before['pets'].items())):
        raise DirectError('open_delta_unverified')
    uid = new.pop()
    pet = after['pets'][uid]
    if pet['petId'] not in RED_IDS or pet['slot'] <= 0 or pet['locked']:
        raise DirectError('opened_pet_not_available_red')
    return uid


async def apply(file, account, client, role_id, state, fresh, *, resumed=None):
    if fresh:
        for i, code in enumerate(CODES, 1):
            step = f'redeem_{i}'
            _, readback = await action(file, account, client, role_id, step, REDEEM,
                                       {'key': code, 'platformType': 'h5'}, state)
            if readback['red_boxes'] != state['red_boxes'] + 1 or readback['pets'] != state['pets']:
                event(file, account, 'unexpected_inventory', step=step, after=readback)
                raise DirectError('redeem_delta_unverified')
            state = readback
            event(file, account, 'action_verified', step=step, after=state)

    opened = list(resumed) if isinstance(resumed, (tuple, list)) else [resumed] if resumed else []
    for i in range(len(opened) + 1, 3):
        step = f'open_red_{i}'
        _, readback = await action(file, account, client, role_id, step, OPEN,
                                   {'itemId': RED_BOX, 'number': 1, 'index': 0}, state)
        try:
            opened.append(opened_red(state, readback))
        except DirectError:
            event(file, account, 'unexpected_inventory', step=step, after=readback)
            raise
        state = readback
        event(file, account, 'action_verified', step=step, after=state)

    first, second = sorted((state['pets'][uid] for uid in opened), key=lambda p: p['slot'])
    if first['slot'] == second['slot']:
        raise DirectError('duplicate_merge_slot')
    args = {'fromSlotUId': {k: first[k] for k in ('slot', 'uId')},
            'toSlotUId': {k: second[k] for k in ('slot', 'uId')},
            'inheritSlot': first['slot']}
    reply, readback = await action(file, account, client, role_id, 'first_merge', MERGE, args, state)
    other = {uid: pet for uid, pet in state['pets'].items() if uid not in opened}
    results = [pet for uid, pet in readback['pets'].items() if uid not in other]
    if (len(results) > 1 or any(readback['pets'].get(uid) != pet for uid, pet in other.items())
            or any(readback[key] != state[key] for key in ('red_boxes', 'gold_boxes'))
            or any(pet['petId'] not in RED_IDS | GOLD_IDS for pet in results)):
        event(file, account, 'unexpected_inventory', step='first_merge', after=readback)
        raise DirectError('merge_delta_unverified')
    gold = [pet for pet in results if pet['petId'] in GOLD_IDS]
    success_flag = reply.get('isSuccess') if isinstance(reply, dict) else None
    if isinstance(success_flag, bool) and success_flag != bool(gold):
        event(file, account, 'unexpected_inventory', step='first_merge', after=readback)
        raise DirectError('merge_receipt_conflicts_with_inventory')
    event(file, account, 'first_merge_gold' if gold else 'first_merge_no_gold',
          role_id=role_id, gold=gold, after=readback)
    return bool(gold)


async def resume_existing_open(receipt, account, client, role_id, state, version):
    events = [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines()]
    if len(events) != 2:
        raise DirectError('first_merge_already_attempted_check_receipt')
    begin, pending = events
    if (begin.get('stage') != 'starter_begin' or begin.get('account') != account
            or begin.get('role_id') != role_id or begin.get('mode') != 'existing'
            or begin.get('rules_version') != version or pending.get('account') != account
            or pending.get('stage') != 'action_submitted' or pending.get('step') != 'open_red_1'
            or pending.get('before', {}).get('red_boxes') != 2):
        raise DirectError('first_merge_already_attempted_check_receipt')
    uid = opened_red(pending['before'], state)
    with receipt.open('a', encoding='utf-8') as file:
        event(file, account, 'action_verified', step='open_red_1', after=state, recovered=True)
        return await apply(file, account, client, role_id, state, False, resumed=uid)


async def run(account, password, root, mode, *, registered_role: RegisteredRole | None = None):
    if registered_role is not None and (
            mode != 'new' or registered_role.account != account or account in EXCLUDED_ACCOUNTS
            or not account_registered(root, account, registered_role.role_id)):
        raise DirectError('registration_session_role_binding')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session) if registered_role is None else None
        version, _ = await check_rules(session)
        if registered_role is None:
            login = await web_login(session, account, password, region)
            role_id, token = number(login.get('roleId')), login.get('roleToken')
        else:
            role_id, token = registered_role.role_id, registered_role.token
        if not role_id or not isinstance(token, str) or not 0 < len(token) <= 16000:
            raise DirectError('game_role_not_verified')
    async with StarterClient(game_credentials(token, 'x')) as client:
        state = await snapshot(client, role_id)
        report('starter_inventory', account=account, role_id=role_id, **state)
        if mode == 'inspect':
            return
        fresh = mode == 'new'
        if fresh and not account_registered(root, account, role_id):
            raise DirectError('missing_verified_registration')
        receipt = root / account / 'direct-first-merge.jsonl'
        if mode == 'existing' and receipt.exists():
            return await resume_existing_open(receipt, account, client, role_id, state, version)
        if state['red_boxes'] != (0 if fresh else 2):
            raise DirectError('unexpected_starting_red_boxes')
        receipt.parent.mkdir(parents=True, exist_ok=True)
        try:
            log = receipt.open('x', encoding='utf-8')
        except FileExistsError:
            raise DirectError('first_merge_already_attempted_check_receipt') from None
        with log:
            event(log, account, 'starter_begin', role_id=role_id, rules_version=version, mode=mode)
            return await apply(log, account, client, role_id, state, fresh)


async def run_accounts(accounts, password, invite, receipts, mode, gold_target,
                       spacing_seconds):
    gold_count = 0
    for account in accounts:
        registered_role = None
        if account in EXCLUDED_ACCOUNTS:
            raise DirectError('account_excluded')
        starter_receipt = receipts / account / 'direct-first-merge.jsonl'
        if mode == 'onboard' and starter_receipt.exists():
            rows = [json.loads(line) for line in starter_receipt.read_text(encoding='utf-8').splitlines()]
            last = rows[-1] if rows else {}
            if (last.get('account') != account or last.get('stage') not in
                    ('first_merge_gold', 'first_merge_no_gold')):
                raise DirectError('existing_first_merge_needs_review')
            gold = last['stage'] == 'first_merge_gold'
            report('first_merge_receipt_verified', account=account, gold=gold)
            if gold:
                gold_count += 1
            if gold_count >= gold_target:
                report('gold_target_reached', account=account, batch_gold_count=gold_count)
                break
            if spacing_seconds:
                await asyncio.sleep(spacing_seconds)
            continue
        if mode == 'onboard':
            receipts_for_account = [receipts / account / name for name in
                                    ('direct-register.jsonl', 'direct-register-retry.jsonl')]
            if any(path.exists() for path in receipts_for_account):
                valid = False
                for receipt in receipts_for_account:
                    if not receipt.is_file():
                        continue
                    rows = [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines()]
                    if (any(row.get('stage') == 'registered' and row.get('account') == account for row in rows)
                            and any(row.get('stage') == 'role_verified' and row.get('account') == account for row in rows)):
                        valid = True
                if not valid:
                    raise DirectError('existing_registration_needs_review')
                report('registration_receipt_verified', account=account)
            else:
                registered_role = await register(account, password, invite, receipts,
                                                 retry_rejected=False)
        step = 'inspect' if mode == 'inspect' else 'existing' if mode == 'first-merge' else 'new'
        gold = await run(account, password, receipts, step,
                         registered_role=registered_role)
        if gold:
            gold_count += 1
            report('gold_found', account=account, batch_gold_count=gold_count)
            if gold_count >= gold_target:
                report('gold_target_reached', account=account, batch_gold_count=gold_count)
                break
        if spacing_seconds:
            await asyncio.sleep(spacing_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('accounts', nargs='+')
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--mode', choices=('inspect', 'first-merge', 'onboard'), default='inspect')
    parser.add_argument('--gold-target', type=int, default=1)
    parser.add_argument('--spacing-seconds', type=float, default=0)
    args = parser.parse_args()
    if not 1 <= args.gold_target <= len(args.accounts):
        parser.error('gold target must be within the supplied account list')
    if not 0 <= args.spacing_seconds <= 10:
        parser.error('invalid spacing seconds')
    if (len(set(args.accounts)) != len(args.accounts)
            or any(not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', account) for account in args.accounts)):
        parser.error('expected unique, explicitly selected accounts')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    invite = sys.stdin.readline().strip() if args.mode == 'onboard' else ''
    if args.mode == 'onboard' and not 1 <= len(invite) <= 128:
        parser.error('expected invitation code on second input line')
    try:
        asyncio.run(run_accounts(args.accounts, password, invite, args.receipts,
                                 args.mode, args.gold_target, args.spacing_seconds))
    except DirectError as exc:
        report('blocked', reason=str(exc))
    except GameError as exc:
        report('blocked', reason=exc.kind, code=exc.code)
    except Exception as exc:
        report('blocked', reason=type(exc).__name__)
    else:
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
