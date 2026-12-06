"""Buy the verified 328-yuan six-box pack with redeemed Hope coins."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone

import aiohttp

from hope_direct import DirectError, GameError, GATEWAY, ORIGIN, PublicResolver, ROLE_ARGS, game_credentials, number, official_gateway, report, web_login
from hope_gold_redeem import PAY_URL, PRODUCT_ID, balance, read_payment_html
from hope_pack_start import first_merge_receipt, verify_assets
from hope_register import event
from hope_pet_rules import check_rules
from hope_starter import GOLD_IDS, StarterClient, snapshot, snapshot_from_role

BOX_IDS = (20020, 20024, 20027, 20025, 20028, 20026)
AMOUNT = '328.00'
GAME_TIMEZONE = timezone(timedelta(hours=8))
CONFIRM_MAX_BYTES = 20000
PENDING_PURCHASE_STAGES = frozenset({'purchase_submitted', 'purchase_unconfirmed',
                                      'purchase_acknowledged', 'purchase_readback'})


class Reader(StarterClient):
    allowed_commands = StarterClient.allowed_commands | {'activity_get'}


async def game_state(client: Reader, role_id: int, first: dict, *, first_pack_only=True,
                     role_data=None) -> dict:
    raw = role_data if role_data is not None else await client.request('role_getroleinfo', ROLE_ARGS)
    state = snapshot_from_role(raw, role_id)
    verify_assets(first, state, before_purchase=first_pack_only)
    if state['gold_boxes'] != 1:
        raise DirectError('protected_gift_egg_changed')
    role = raw.get('role', raw) if isinstance(raw, dict) else None
    if not isinstance(role, dict) or number(role.get('roleId', role.get('id'))) != role_id:
        raise DirectError('role_read_identity')
    items = role.get('items')
    if not isinstance(items, dict):
        raise DirectError('items_unavailable')
    boxes = {}
    for item in BOX_IDS:
        row = items.get(str(item), items.get(item, {}))
        if not isinstance(row, dict):
            raise DirectError('item_shape')
        value = row.get('quantity', 0)
        if not re.fullmatch(r'[0-9]+', str(value)):
            raise DirectError('item_quantity_shape')
        boxes[str(item)] = int(value)
    activity = await client.request('activity_get', {})
    base = activity.get('activity', activity) if isinstance(activity, dict) else None
    if not isinstance(base, dict):
        raise DirectError('activity_shape')
    shop = base.get('activityShop', {}).get('1', {})
    record = shop.get('record', {}).get(str(PRODUCT_ID))
    if not isinstance(record, dict):
        raise DirectError('product_record_missing')
    buy_count = number(record.get('buyQuantity'))
    return {'boxes': boxes, 'buy_count': buy_count,
            'gold_pet_ids': [p['petId'] for p in state['pets'].values() if p['petId'] in GOLD_IDS]}


async def pay_page(session: aiohttp.ClientSession, role_id: int, token: str) -> tuple[dict, dict]:
    params = {'roleToken': token, 'serverId': 1102, 'roleId': role_id,
              'goodsId': PRODUCT_ID}
    for attempt in range(3):
        async with session.get(PAY_URL, params=params, allow_redirects=False) as res:
            if res.status != 200:
                raise DirectError('pay_page_http')
            source = await read_payment_html(res)
        match = re.search(r'var C\s*=\s*(\{[^;]+\});', source)
        if match:
            try:
                page = json.loads(match.group(1))
                break
            except ValueError:
                pass
        if attempt < 2:
            await asyncio.sleep(0.4 * (attempt + 1))
    else:
        raise DirectError('pay_page_shape')
    if (page.get('goodsId') != PRODUCT_ID or page.get('kind') != 'activity'
            or page.get('amount') != AMOUNT or page.get('type') != 0
            or page.get('activityId') != 0 or not isinstance(page.get('orderKey'), str)
            or not 12 <= len(page['orderKey']) <= 200):
        raise DirectError('pay_page_product_mismatch')
    coin, platform = page.get('coin'), page.get('balance')
    if type(coin) is not int or not isinstance(platform, str):
        raise DirectError('pay_page_balance_shape')
    return page, params


def purchase_file(receipts: Path, account: str, round_number: int) -> Path:
    suffix = '' if round_number == 1 else f'-r{round_number}'
    return receipts / account / f'direct-328-purchase{suffix}.jsonl'


async def read_confirm_reply(response):
    if response.status != 200:
        raise DirectError('confirm_http_' + str(response.status))
    raw = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        if len(raw) + len(chunk) > CONFIRM_MAX_BYTES:
            raise DirectError('confirm_response_too_large')
        raw.extend(chunk)
    return json.loads(raw)


def purchase_matches(before, after, coin_before, wallet, round_number, expected_after_count=None):
    expected = round_number if expected_after_count is None else expected_after_count
    return (wallet['coin'] == coin_before - 328 and after['buy_count'] == expected
            and all(after['boxes'][str(i)] == before['boxes'][str(i)] + 1 for i in BOX_IDS))


def expected_daily_count(receipts: Path, account: str, role_id: int,
                         round_number: int, now: datetime) -> int:
    """Count earlier verified purchases on this game's local calendar day."""
    day = now.astimezone(GAME_TIMEZONE).date()
    count = 0
    for previous_round in range(1, round_number):
        previous = purchase_file(receipts, account, previous_round)
        if not previous.is_file():
            raise DirectError('prior_purchase_receipt_missing')
        rows = [json.loads(line) for line in previous.read_text(encoding='utf-8').splitlines()]
        result = rows[-1] if rows else {}
        submitted = [row for row in rows if row.get('stage') == 'purchase_submitted']
        historical = (previous_round == 1
                      and result.get('origin') == 'historical_report_and_live_inventory')
        if (result.get('stage') != 'purchase_verified' or result.get('account') != account
                or result.get('role_id') != role_id or result.get('round', 1) != previous_round
                or result.get('coin_spent') != 328
                or (not historical and (len(submitted) != 1
                    or submitted[0].get('account') != account
                    or submitted[0].get('role_id') != role_id
                    or submitted[0].get('round', 1) != previous_round))):
            raise DirectError('prior_purchase_not_verified')
        try:
            if historical:
                # The report predates this runtime; its exact purchase time was not saved.
                cutoff = datetime.fromisoformat(result['source_as_of']).astimezone(GAME_TIMEZONE).date()
                if cutoff >= day:
                    raise DirectError('historical_purchase_day_unverified')
                continue
            purchase_day = datetime.fromisoformat(submitted[0]['at']).astimezone(
                GAME_TIMEZONE).date()
        except (KeyError, TypeError, ValueError):
            raise DirectError('prior_purchase_time_unverified') from None
        if purchase_day == day:
            count += 1
    return count


async def reconcile_first_purchase(account: str, password: str, receipts: Path, *,
                                   allow_no_gold=False) -> None:
    """Verify a pending first purchase from inventory and wallet without a second submission."""
    file = purchase_file(receipts, account, 1)
    original = file.read_bytes()
    rows = [json.loads(line) for line in original.splitlines()]
    boxes = {str(i) for i in BOX_IDS}
    if (not rows or rows[0].get('stage') != 'purchase_submitted'
            or any(r.get('account') != account or r.get('stage') not in PENDING_PURCHASE_STAGES
                   for r in rows)
            or any(r.get('stage') == 'purchase_submitted' for r in rows[1:])):
        raise DirectError('purchase_pending_receipt_shape')
    submit = rows[0]
    before = submit.get('before')
    if (submit.get('round') != 1 or submit.get('product_id') != PRODUCT_ID
            or submit.get('amount') != AMOUNT or submit.get('currency') != 'hope_coin'
            or type(submit.get('role_id')) is not int or submit['role_id'] <= 0
            or type(submit.get('coin_before')) is not int or submit['coin_before'] < 328
            or not re.fullmatch(r'[0-9a-f]{64}', str(submit.get('order_hash')))
            or not isinstance(before, dict) or before.get('buy_count') != 0
            or not isinstance(before.get('boxes'), dict) or set(before['boxes']) != boxes
            or any(type(x) is not int or x < 0 for x in before['boxes'].values())):
        raise DirectError('purchase_pending_receipt_shape')
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=17), trust_env=False) as session:
        region = await official_gateway(session)
        await check_rules(session)
        login = await web_login(session, account, password, region)
        role_id, token = number(login.get('roleId')), login.get('roleToken')
        if role_id != submit['role_id'] or not isinstance(token, str) or not token:
            raise DirectError('purchase_pending_role_mismatch')
        first = first_merge_receipt(receipts, account, role_id, allow_no_gold=allow_no_gold)
        async with Reader(game_credentials(token, 'x')) as client:
            after = await game_state(client, role_id, first)
        wallet = await balance(session, role_id, token)
    if not purchase_matches(before, after, submit['coin_before'], wallet, 1):
        raise DirectError('purchase_claim_not_verified')
    if file.read_bytes() != original:
        raise DirectError('purchase_pending_receipt_changed')
    with file.open('a', encoding='utf-8') as log:
        event(log, account, 'purchase_readback', after=after, wallet=wallet, recovered=True)
        event(log, account, 'purchase_verified', role_id=role_id, round=1, coin_spent=328,
              after=after, recovered=True)


async def run(account: str, password: str, receipts: Path, round_number: int = 1, *,
              allow_no_gold: bool = False) -> None:
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=17), trust_env=False) as session:
        region = await official_gateway(session)
        await check_rules(session)
        login = await web_login(session, account, password, region)
        role_id, token = number(login.get('roleId')), login.get('roleToken')
        if not role_id or not isinstance(token, str):
            raise DirectError('role_not_verified')
        first = first_merge_receipt(receipts, account, role_id, allow_no_gold=allow_no_gold)
        async with Reader(game_credentials(token, 'x')) as client:
            await buy_connected(session, client, account, receipts, role_id, token, first, round_number)


async def buy_connected(session, client, account, receipts, role_id, token, first, round_number=1,
                        *, role_data=None, deadline=None):
    before = await game_state(client, role_id, first, first_pack_only=round_number == 1,
                              role_data=role_data)
    page, params = await pay_page(session, role_id, token)
    if page['coin'] < 328:
        raise DirectError('insufficient_hope_coins')
    expected_before_count = expected_daily_count(
        receipts, account, role_id, round_number, datetime.now().astimezone())
    if before['buy_count'] != expected_before_count:
        raise DirectError('purchase_count_unexpected')
    if round_number > 1:
        if any(before['boxes'][str(i)] != 0 for i in (20027, 20028)):
            raise DirectError('prior_egg_boxes_unopened')
    if deadline is not None and datetime.now(timezone.utc) >= deadline:
        raise DirectError('purchase_deadline_reached')
    file = purchase_file(receipts, account, round_number)
    try:
        log = file.open('x', encoding='utf-8')
    except FileExistsError:
        raise DirectError('purchase_already_attempted_check_receipt') from None
    with log:
        event(log, account, 'purchase_submitted', role_id=role_id,
              round=round_number,
              product_id=PRODUCT_ID, amount=AMOUNT, currency='hope_coin',
              coin_before=page['coin'], order_hash=hashlib.sha256(page['orderKey'].encode()).hexdigest(),
              before=before)
        url = GATEWAY + '/xy-pay-center/confirm'
        body = {'goodsId': PRODUCT_ID, 'activityId': 0, 'type': 0,
                'orderKey': page['orderKey'], 'payWith': 'coin'}
        try:
            async with session.post(url, params=params, json=body,
                    allow_redirects=False) as res:
                reply = await read_confirm_reply(res)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, DirectError) as exc:
            reason = str(exc) if isinstance(exc, DirectError) else type(exc).__name__
            event(log, account, 'purchase_unconfirmed', reason=reason)
            raise DirectError('purchase_unconfirmed_check_receipt') from None
        if not isinstance(reply, dict) or type(reply.get('code')) is not int:
            event(log, account, 'purchase_unconfirmed', reason='reply_shape')
            raise DirectError('purchase_unconfirmed_check_receipt')
        if reply['code'] != 0:
            event(log, account, 'purchase_rejected', code=reply['code'])
            raise DirectError('purchase_rejected')
        event(log, account, 'purchase_acknowledged', reply_code=0)
        for attempt in range(12):
            await asyncio.sleep(1 if attempt else 0)
            after = await game_state(client, role_id, first, first_pack_only=round_number == 1)
            wallet = await balance(session, role_id, token)
            if (after['buy_count'] >= before['buy_count'] + 1
                    or all(after['boxes'][str(i)] >= before['boxes'][str(i)] + 1 for i in BOX_IDS)):
                break
        event(log, account, 'purchase_readback', after=after, wallet=wallet)
        if not purchase_matches(before, after, page['coin'], wallet, round_number,
                                expected_before_count + 1):
            raise DirectError('purchase_readback_needs_review')
        event(log, account, 'purchase_verified', role_id=role_id,
              round=round_number, coin_spent=328, after=after)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--round', type=int, default=1)
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account) or not 1 <= args.round <= 4:
        parser.error('expected an explicit account')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        asyncio.run(run(args.account, password, args.receipts, args.round))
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
