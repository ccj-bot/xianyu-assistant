"""Open purchased bright eggs and merge equal-quality non-gold pets."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from hope_328_buy import PRODUCT_ID
from hope_direct import DirectError, GameError, PublicResolver, ROLE_ARGS, game_credentials, number, official_gateway, report, web_login
from hope_pack_start import first_merge_receipt, verify_assets
from hope_pet_rules import check_rules
from hope_starter import GOLD_BOX, StarterClient, qty
from hope_shared_web_gate import GATE

EGG = 37013
ACTION_SPACING_SECONDS = 0.25


def action_spacing():
    configured = os.environ.get('HOPE_PACK_ACTION_SECONDS')
    if configured is None:
        return ACTION_SPACING_SECONDS
    if configured not in ('0.20', '0.25'):
        raise DirectError('harvest_spacing_invalid')
    return float(configured)


class HarvestClient(StarterClient):
    allowed_commands = StarterClient.allowed_commands | {'pet_openegg'}


def record(file, account, stage, *, durable=True, **details):
    row = {'at': datetime.now(timezone.utc).isoformat(), 'account': account,
           'stage': stage, **details}
    file.write(json.dumps(row, ensure_ascii=True) + '\n')
    file.flush()
    if durable:
        os.fsync(file.fileno())
    if stage in ('harvest_begin', 'harvest_complete', 'harvest_paused',
                 'action_unverified', 'unexpected_result'):
        checkpoint = details.get('after') or details.get('before') or {}
        report(stage, account=account,
               eggs=checkpoint.get('eggs'),
               gold_count=checkpoint.get('gold_count'),
               reason=details.get('reason'))


def clean_pet(raw, slot, color_map):
    if not isinstance(raw, dict):
        raise DirectError('pet_shape')
    pet_id = number(raw.get('petId'))
    if pet_id not in color_map:
        raise DirectError('unknown_pet_id')
    uid = raw.get('uId')
    if not isinstance(uid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', uid):
        raise DirectError('pet_uid_shape')
    return {'uId': uid, 'petId': pet_id, 'color': color_map[pet_id],
            'slot': slot, 'level': number(raw.get('level')),
            'exp': number(raw.get('exp')), 'locked': bool(raw.get('isLocked')),
            'used': any(number(raw.get(k)) for k in ('quenchConsume', 'talentConsume',
                'talentAttack', 'talentHp', 'quenchId')) or bool(raw.get('quenches'))
            or any(isinstance(v, dict) and (number(v.get('groupCnt')) or v.get('quenches'))
                   for v in (raw.get('quenchInfoMap') or {}).values())}


async def state(client, role_id, color_map, *, egg_item=EGG):
    body = await client.request('role_getroleinfo', ROLE_ARGS)
    return state_from_role(body, role_id, color_map, egg_item=egg_item)


def state_from_role(body, role_id, color_map, *, egg_item=EGG):
    if egg_item not in (37011, 37012, 37013):
        raise DirectError('egg_item_not_authorized')
    role = body.get('role', body) if isinstance(body, dict) else None
    if not isinstance(role, dict) or number(role.get('roleId', role.get('id'))) != role_id:
        raise DirectError('role_identity')
    pet_data, items = role.get('petData'), role.get('items')
    if not isinstance(pet_data, dict) or not isinstance(items, dict):
        raise DirectError('role_inventory_shape')
    slots = pet_data.get('pets')
    unlocked = number(pet_data.get('unlockedSlot'))
    if not isinstance(slots, dict) or not 1 <= unlocked <= 16:
        raise DirectError('pet_slots_shape')
    pets = {}
    for key, raw in slots.items():
        if raw is None or raw == 0:
            continue
        if not re.fullmatch(r'-?[0-9]+', str(key)):
            raise DirectError('pet_slot_key')
        pet = clean_pet(raw, int(key), color_map)
        if pet['uId'] in pets:
            raise DirectError('duplicate_pet_uid')
        pets[pet['uId']] = pet
    entry = items.get(str(egg_item), items.get(egg_item, {}))
    if not isinstance(entry, dict) or not re.fullmatch(r'\d+', str(entry.get('quantity', 0))):
        raise DirectError('egg_inventory_shape')
    occupied = {p['slot'] for p in pets.values() if p['slot'] > 0}
    return {'eggs': int(entry.get('quantity', 0)), 'pets': pets,
            'free_slots': sum(i not in occupied for i in range(1, unlocked + 1)),
            'gold_count': sum(p['color'] == 7 for p in pets.values()),
            'gold_boxes': qty(items, GOLD_BOX)}


def state_from_reply(before, reply, role_id, color_map, *, egg_item=EGG):
    """Apply the server's changed slots and items to the last observed inventory."""
    if egg_item not in (37011, 37012, 37013):
        raise DirectError('egg_item_not_authorized')
    role = reply.get('role') if isinstance(reply, dict) else None
    if not isinstance(role, dict):
        raise DirectError('pet_reply_inventory_missing')
    if ('roleId' in role or 'id' in role) and number(role.get('roleId', role.get('id'))) != role_id:
        raise DirectError('role_identity')
    patch = role.get('petData')
    slots = patch.get('pets') if isinstance(patch, dict) else None
    if not isinstance(slots, dict):
        raise DirectError('pet_reply_inventory_missing')
    pets = dict(before['pets'])
    unlocked = before['free_slots'] + sum(p['slot'] > 0 for p in pets.values())
    unlocked = number(patch.get('unlockedSlot', unlocked))
    if not 1 <= unlocked <= 16:
        raise DirectError('pet_slots_shape')
    for key, raw in slots.items():
        if not re.fullmatch(r'-?[0-9]+', str(key)):
            raise DirectError('pet_slot_key')
        slot = int(key)
        pets = {uid: pet for uid, pet in pets.items() if pet['slot'] != slot}
        if raw is not None and raw != 0:
            pet = clean_pet(raw, slot, color_map)
            if pet['uId'] in pets:
                raise DirectError('duplicate_pet_uid')
            pets[pet['uId']] = pet
    items = role.get('items', {})
    if not isinstance(items, dict):
        raise DirectError('role_inventory_shape')
    eggs = qty(items, egg_item) if str(egg_item) in items or egg_item in items else before['eggs']
    gift = qty(items, GOLD_BOX) if str(GOLD_BOX) in items or GOLD_BOX in items else before['gold_boxes']
    occupied = {p['slot'] for p in pets.values() if p['slot'] > 0}
    return {'eggs': eggs, 'pets': pets,
            'free_slots': sum(i not in occupied for i in range(1, unlocked + 1)),
            'gold_count': sum(p['color'] == 7 for p in pets.values()), 'gold_boxes': gift}


def pair_for_merge(current):
    groups = {}
    for pet in current['pets'].values():
        if (pet['slot'] <= 0 or pet['color'] >= 7 or pet['locked']
                or pet['level'] != 1 or pet['exp'] or pet['used']):
            continue
        groups.setdefault(pet['color'], []).append(pet)
    for color in sorted(groups):
        group = sorted(groups[color], key=lambda pet: pet['slot'])
        if len(group) >= 2:
            return color, group[0], group[1]
    return None


def verify_open(before, after):
    new = set(after['pets']) - set(before['pets'])
    if (after['eggs'] != before['eggs'] - 1 or len(new) != 1
            or after['gold_boxes'] != before['gold_boxes']
            or after['free_slots'] != before['free_slots'] - 1
            or any(after['pets'].get(uid) != p for uid, p in before['pets'].items())):
        raise DirectError('egg_open_delta')
    pet = after['pets'][new.pop()]
    if pet['level'] != 1 or pet['exp'] or pet['used']:
        raise DirectError('opened_pet_state')
    return pet


def verify_merge(before, after, pair):
    color, first, second = pair
    original = {first['uId'], second['uId']}
    others = {uid: p for uid, p in before['pets'].items() if uid not in original}
    if (color >= 7 or before == after
            or any(before['pets'].get(p['uId']) != p for p in (first, second))
            or after['eggs'] != before['eggs']
            or after['gold_boxes'] != before['gold_boxes']
            or any(after['pets'].get(uid) != p for uid, p in others.items())
            or after['gold_count'] < before['gold_count']):
        raise DirectError('merge_delta')
    result = [p for uid, p in after['pets'].items() if uid not in others]
    # Native inventory shows failed merges can retain an input and create
    # lower-quality pets. Protect everything outside the two materials rather
    # than imposing an unobserved count/quality outcome on the server.
    if any(not 1 <= p['color'] <= 7 or p['level'] != 1 or p['exp'] or p['used']
           for p in result):
        raise DirectError('merge_result_state')
    return max(result, key=lambda p: p['color']) if result else None


def merge_params(pair):
    color, first, second = pair
    return {'fromSlotUId': {'slot': first['slot'], 'uId': first['uId']},
            'toSlotUId': {'slot': second['slot'], 'uId': second['uId']},
            'inheritSlot': first['slot'] if color >= 4 else 0}


def record_recovered_action(log, account, submitted, current):
    """Complete a submitted receipt only when the live inventory proves its result."""
    before, step = submitted['before'], submitted['step']
    params = submitted['params']
    pair = pair_for_merge(before)
    if step == 'merge' and pair and params == merge_params(pair):
        result = verify_merge(before, current, pair)
    elif (step == 'open_egg' and not pair and params == {'itemId': EGG}
          and before['eggs'] > 0 and before['free_slots'] > 0):
        result = verify_open(before, current)
    else:
        raise DirectError('harvest_pending_action_mismatch')
    record(log, account, 'action_verified', step=step, result=result,
           before=before, after=current, recovered='inventory_readback')


def pending_harvest(rows, account):
    last = rows[-1] if rows else {}
    if last.get('account') != account:
        raise DirectError('harvest_receipt_needs_reconciliation')
    if last.get('stage') == 'action_submitted':
        return last
    if last.get('stage') == 'unexpected_result':
        submitted = rows[-2] if len(rows) >= 2 else {}
        before = last.get('before')
        pair = pair_for_merge(before) if isinstance(before, dict) else None
        merge_unchanged = (last.get('reason') == 'merge_delta'
                           and last.get('step') == 'merge' and pair is not None
                           and submitted.get('params') == merge_params(pair))
        open_unchanged = (last.get('reason') == 'egg_open_delta'
                          and last.get('step') == 'open_egg' and pair is None
                          and isinstance(before, dict)
                          and before.get('eggs', 0) > 0 and before.get('free_slots', 0) > 0
                          and submitted.get('params') == {'itemId': EGG})
        if (last.get('after') == before and isinstance(before, dict)
                and submitted.get('stage') == 'action_submitted'
                and submitted.get('account') == account
                and submitted.get('step') == last.get('step')
                and submitted.get('before') == before
                and (merge_unchanged or open_unchanged)):
            return submitted
        raise DirectError('harvest_unexpected_result_needs_review')
    if last.get('stage') == 'action_unverified':
        submitted = rows[-2] if len(rows) >= 2 else {}
        if (submitted.get('stage') == 'action_submitted' and submitted.get('account') == account
                and all(submitted.get(key) == last.get(key) for key in ('step', 'before'))):
            return submitted
        raise DirectError('harvest_pending_action_mismatch')
    return None


def confirmed_rejection(last, submitted, current):
    if (last.get('stage') != 'action_unverified' or last.get('phase') != 'command'
            or last.get('reason') != 'rejected' or last.get('error_code') != 1001
            or submitted.get('before') != current):
        return False
    pair = pair_for_merge(current)
    return (submitted.get('step') == 'merge' and pair is not None
            and submitted.get('params') == merge_params(pair))


def verified_purchase(root, account, role_id, round_number):
    suffix = '' if round_number == 1 else f'-r{round_number}'
    file = root / account / f'direct-328-purchase{suffix}.jsonl'
    if not file.is_file():
        raise DirectError('purchase_receipt_missing')
    rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
    last = rows[-1] if rows else {}
    if (last.get('stage') != 'purchase_verified' or last.get('account') != account
            or last.get('role_id') != role_id or last.get('coin_spent') != 328
            or last.get('round', 1) != round_number):
        raise DirectError('purchase_receipt_mismatch')


@asynccontextmanager
async def harvest_connection(account, password, root, round_number, *, allow_no_gold=False,
                             connection_values=None):
    """Hold the login gate until this game's token has an authenticated socket."""
    if connection_values is not None:
        verified_purchase(root, account, connection_values[1], round_number)
        yield connection_values
        return
    async with AsyncExitStack() as resources:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
                timeout=aiohttp.ClientTimeout(total=20), trust_env=False) as session:
            zone = await official_gateway(session)
            version, color_map = await check_rules(session, need_colors=True)
            async with GATE:
                login = await web_login(session, account, password, zone)
                role_id, token = number(login.get('roleId')), login.get('roleToken')
                if not role_id or not isinstance(token, str):
                    raise DirectError('role_not_verified')
                first = first_merge_receipt(root, account, role_id, allow_no_gold=allow_no_gold)
                verified_purchase(root, account, role_id, round_number)
                client = await resources.enter_async_context(HarvestClient(game_credentials(token, 'x')))
                current = await state(client, role_id, color_map)
                verify_assets(first, current)
        yield client, role_id, version, color_map, first, current


async def run(account, password, root, max_actions, round_number=1, *, allow_no_gold=False,
              action_spacing_seconds=None, connection_values=None, use_reply_state=False):
    spacing = action_spacing() if action_spacing_seconds is None else action_spacing_seconds
    if not isinstance(spacing, (int, float)) or not 0 <= spacing <= 60:
        raise DirectError('harvest_spacing_invalid')
    async with harvest_connection(account, password, root, round_number,
                                   allow_no_gold=allow_no_gold,
                                   connection_values=connection_values) as values:
        client, role_id, version, color_map, first, current = values
        suffix = '' if round_number == 1 else f'-r{round_number}'
        file = root / account / f'direct-328-harvest{suffix}.jsonl'
        pending = None
        if file.exists():
            rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
            pending = pending_harvest(rows, account)
            if pending is None:
                last = rows[-1]
                previous = last.get('after', last.get('before'))
                previous_shape = (current if isinstance(previous, dict) and 'gold_boxes' in previous
                                  else {k: v for k, v in current.items() if k != 'gold_boxes'})
                if (last.get('stage') not in ('harvest_begin', 'action_verified', 'harvest_paused',
                                              'action_rejected_no_change')
                        or previous != previous_shape):
                    raise DirectError('harvest_receipt_needs_reconciliation')
            log = file.open('a', encoding='utf-8')
        else:
            log = file.open('x', encoding='utf-8')
        with log:
            if pending is not None:
                if confirmed_rejection(rows[-1], pending, current):
                    record(log, account, 'action_rejected_no_change', step=pending['step'],
                           before=current, after=current, error_code=1001)
                    report('harvest_rejection_rechecked', account=account, eggs=current['eggs'])
                else:
                    record_recovered_action(log, account, pending, current)
                    report('harvest_reconciled', account=account, step=pending['step'], eggs=current['eggs'])
            record(log, account, 'harvest_begin', role_id=role_id,
                   rules_version=version, product_id=PRODUCT_ID,
                   round=round_number, action_spacing_seconds=spacing,
                   inventory_source='command_reply' if use_reply_state else 'role_readback',
                   before=current)
            for action_index in range(1, max_actions + 1):
                pair = pair_for_merge(current)
                if pair:
                    params = merge_params(pair)
                    step = 'merge'
                    command = 'pet_merge'
                elif current['eggs'] > 0 and current['free_slots'] > 0:
                    params = {'itemId': EGG}
                    step = 'open_egg'
                    command = 'pet_openegg'
                else:
                    reason = ('board_full' if current['eggs'] else 'all_eggs_processed')
                    if use_reply_state:
                        final = await state(client, role_id, color_map)
                        if final != current:
                            record(log, account, 'unexpected_result', reason='final_inventory_delta',
                                   before=current, after=final)
                            raise DirectError('final_inventory_delta')
                    record(log, account, 'harvest_complete' if not current['eggs'] else 'harvest_paused',
                           reason=reason, after=current)
                    return current
                record(log, account, 'action_submitted', step=step,
                       params=params, before=current)
                phase = 'command'
                try:
                    reply = await client.request(command, params)
                    phase = 'readback'
                    if use_reply_state:
                        try:
                            after = state_from_reply(current, reply, role_id, color_map)
                        except DirectError:
                            after = await state(client, role_id, color_map)
                    else:
                        after = await state(client, role_id, color_map)
                except (GameError, TimeoutError) as exc:
                    reason = exc.kind if isinstance(exc, GameError) else 'TimeoutError'
                    code = exc.code if isinstance(exc, GameError) else None
                    record(log, account, 'action_unverified', step=step,
                           reason=reason, error_code=code, phase=phase, before=current)
                    raise
                try:
                    result = (verify_merge(current, after, pair) if pair
                              else verify_open(current, after))
                except DirectError as exc:
                    record(log, account, 'unexpected_result', step=step,
                           reason=str(exc), before=current, after=after,
                           reply_success=reply.get('isSuccess') if isinstance(reply, dict) else None)
                    raise
                record(log, account, 'action_verified', step=step,
                       result=result, reply_success=reply.get('isSuccess') if isinstance(reply, dict) else None,
                       before=current, after=after, durable=not use_reply_state)
                if after['gold_count'] > current['gold_count'] or action_index % 20 == 0:
                    report('harvest_progress', account=account, actions=action_index,
                           eggs=after['eggs'], gold_count=after['gold_count'],
                           new_gold=after['gold_count'] - current['gold_count'])
                current = after
                await asyncio.sleep(spacing)
            record(log, account, 'harvest_paused', reason='max_actions', after=current)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--max-actions', type=int, default=500)
    parser.add_argument('--round', type=int, default=1)
    args = parser.parse_args()
    if (not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account)
            or not 1 <= args.max_actions <= 1000 or not 1 <= args.round <= 4):
        parser.error('invalid account or max actions')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        asyncio.run(run(args.account, password, args.receipts, args.max_actions, args.round))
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
