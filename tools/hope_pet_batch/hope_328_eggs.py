"""Open one purchased 328 pack's selectable egg box and inspect its pet."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import aiohttp

from hope_direct import DirectError, GameError, ROLE_ARGS, PublicResolver, game_credentials, number, official_gateway, report, web_login
from hope_pack_start import first_merge_receipt, verify_assets
from hope_register import event
from hope_pet_rules import check_rules
from hope_starter import GOLD_IDS, StarterClient, snapshot, snapshot_from_role

EGG = 37013
BOX_IDS = (20027, 20028)
CHOICE_INDEX = 4
EGGS_PER_BOX = 80


class EggClient(StarterClient):
    allowed_commands = StarterClient.allowed_commands | {'pet_openegg'}


async def inventory(client: EggClient, role_id: int, first: dict) -> dict:
    data = await client.request('role_getroleinfo', ROLE_ARGS)
    role = data.get('role', data) if isinstance(data, dict) else None
    if not isinstance(role, dict) or number(role.get('roleId', role.get('id'))) != role_id:
        raise DirectError('role_identity')
    items = role.get('items')
    if not isinstance(items, dict):
        raise DirectError('items_unavailable')
    quantities = {}
    for item in (*BOX_IDS, EGG):
        row = items.get(str(item), items.get(item, {}))
        if not isinstance(row, dict) or not re.fullmatch(r'\d+', str(row.get('quantity', 0))):
            raise DirectError('item_quantity_shape')
        quantities[str(item)] = int(row.get('quantity', 0))
    state = snapshot_from_role(data, role_id)
    verify_assets(first, state)
    return {'quantities': quantities, 'pets': state['pets'], 'gold_boxes': state['gold_boxes']}


def purchased(root: Path, account: str, role_id: int, round_number: int) -> None:
    suffix = '' if round_number == 1 else f'-r{round_number}'
    file = root / account / f'direct-328-purchase{suffix}.jsonl'
    if not file.is_file():
        raise DirectError('purchase_receipt_missing')
    rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
    result = rows[-1] if rows else {}
    if (result.get('stage') != 'purchase_verified' or result.get('account') != account
            or result.get('role_id') != role_id or result.get('coin_spent') != 328
            or result.get('round', 1) != round_number):
        raise DirectError('purchase_not_verified')


async def run(account: str, password: str, root: Path, box: int, round_number: int = 1, *,
              allow_no_gold: bool = False) -> None:
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session)
        await check_rules(session)
        login = await web_login(session, account, password, region)
        role_id, token = number(login.get('roleId')), login.get('roleToken')
        if not role_id or not isinstance(token, str):
            raise DirectError('role_not_verified')
        first = first_merge_receipt(root, account, role_id, allow_no_gold=allow_no_gold)
        purchased(root, account, role_id, round_number)
    async with EggClient(game_credentials(token, 'x')) as client:
        await select_connected(client, account, root, role_id, first, box, round_number)


async def select_connected(client, account, root, role_id, first, box, round_number=1):
    purchased(root, account, role_id, round_number)
    current = await inventory(client, role_id, first)
    suffix = '' if round_number == 1 else f'-r{round_number}'
    receipt = root / account / f'direct-328-box-{box}{suffix}.jsonl'
    recovered = False
    if receipt.exists():
        rows = [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines()]
        if (len(rows) != 2 or rows[0].get('stage') != 'box_submitted'
                or rows[1].get('stage') != 'box_unexpected'
                or any(row.get('account') != account or row.get('box') != box for row in rows)):
            raise DirectError('box_already_attempted_check_receipt')
        before, after_box = rows[0].get('before'), current
        observed = {k: after_box[k] for k in ('quantities', 'pets')}
        if (not isinstance(before, dict)
                or rows[1].get('after') not in (after_box, observed)
                or before['quantities'][str(box)] != 1
                or after_box['quantities'][str(box)] != 0
                or after_box['quantities'][str(EGG)] != before['quantities'][str(EGG)] + EGGS_PER_BOX
                or after_box['pets'] != before['pets']
                or after_box['gold_boxes'] != before.get('gold_boxes', after_box['gold_boxes'])):
            raise DirectError('box_recovery_needs_review')
        log = receipt.open('a', encoding='utf-8')
        recovered = True
    else:
        before = current
        if before['quantities'][str(box)] != 1:
            raise DirectError('expected_one_select_box')
        try:
            log = receipt.open('x', encoding='utf-8')
        except FileExistsError:
            raise DirectError('box_already_attempted_check_receipt') from None
    with log:
        if not recovered:
            event(log, account, 'box_submitted', box=box, index=CHOICE_INDEX,
                  before=before)
            try:
                reply = await client.request('item_openpack',
                    {'itemId': box, 'number': 1, 'index': CHOICE_INDEX})
                after_box = await inventory(client, role_id, first)
            except GameError as exc:
                event(log, account, 'box_unverified', box=box, reason=exc.kind,
                      error_code=exc.code)
                raise
            if (after_box['quantities'][str(box)] != before['quantities'][str(box)] - 1
                    or after_box['quantities'][str(EGG)] != before['quantities'][str(EGG)] + EGGS_PER_BOX
                    or after_box['pets'] != before['pets']
                    or after_box['gold_boxes'] != before['gold_boxes']):
                event(log, account, 'box_unexpected', box=box, after=after_box,
                      reply_keys=sorted(reply) if isinstance(reply, dict) else [])
                raise DirectError('box_choice_not_bright_egg')
        event(log, account, 'box_verified', box=box, egg=EGG,
              egg_count=EGGS_PER_BOX, after=after_box, recovered=recovered)
        event(log, account, 'egg_submitted', egg=EGG, before=after_box)
        try:
            await client.request('pet_openegg', {'itemId': EGG})
            after_egg = await inventory(client, role_id, first)
        except GameError as exc:
            event(log, account, 'egg_unverified', reason=exc.kind,
                  error_code=exc.code)
            raise
        new = set(after_egg['pets']) - set(after_box['pets'])
        if (len(new) != 1 or after_egg['quantities'][str(EGG)] != after_box['quantities'][str(EGG)] - 1
                or after_egg['gold_boxes'] != after_box['gold_boxes']
                or any(after_egg['pets'].get(uid) != pet for uid, pet in after_box['pets'].items())):
            event(log, account, 'egg_unexpected', after=after_egg)
            raise DirectError('egg_result_unverified')
        pet = after_egg['pets'][new.pop()]
        event(log, account, 'egg_verified', egg=EGG, pet=pet,
              gold=pet['petId'] in GOLD_IDS, after=after_egg)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--box', type=int, choices=BOX_IDS, required=True)
    parser.add_argument('--round', type=int, default=1)
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account) or not 1 <= args.round <= 4:
        parser.error('expected an explicit account')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        asyncio.run(run(args.account, password, args.receipts, args.box, args.round))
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
