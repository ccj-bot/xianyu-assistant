"""Redeem the remaining codes for an eligible first pack, with receipts."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import aiohttp

from hope_direct import DirectError, GameError, ORIGIN, PublicResolver, ROLE_ARGS, game_credentials, number, official_gateway, report, web_login
from hope_pack_start import first_merge_receipt, verify_assets
from hope_register import event
from hope_pet_rules import check_rules
from hope_starter import StarterClient, snapshot

PAY_URL = ORIGIN + '/__proxy/28080/xy-pay-center'
PRODUCT_ID = 6
CODES = ('xwxy666', 'xwxy888', 'xwxy111', 'xwxy222', '公测送财神',
         *(f'bc{i:03d}' for i in range(1, 8)), 'ycbc001')
COIN_CODES = ('xwxy888', 'bc001', 'bc003', 'ycbc001')


async def read_payment_html(response) -> str:
    """Read the complete streamed page, up to the known page size boundary."""
    body = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        if len(body) + len(chunk) > 64000:
            raise DirectError('pay_page_too_large')
        body.extend(chunk)
    return body.decode('utf-8', 'replace')


def completed_codes(file: Path, account: str, role_id: int) -> list[str]:
    if not file.exists():
        return []
    rows = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]
    if not rows or rows[0].get('stage') != 'redeem_begin' or rows[0].get('role_id') != role_id:
        raise DirectError('gold_codes_receipt_needs_review')
    pending = None
    unverified = False
    done = []
    for row in rows:
        if row.get('account') != account:
            raise DirectError('gold_codes_receipt_identity')
        if row.get('stage') == 'code_submitted':
            if pending is not None:
                raise DirectError('gold_codes_pending_action')
            pending = row.get('code')
        elif row.get('stage') == 'code_acknowledged':
            if row.get('code') != pending or (unverified and row.get('recovered') is not True):
                raise DirectError('gold_codes_receipt_order')
            done.append(pending)
            pending = None
            unverified = False
        elif row.get('stage') == 'code_unverified':
            if (row.get('code') == pending and row.get('reason') == 'rejected'
                    and row.get('error_code') == 1004):
                done.append(pending)
                pending = None
            elif row.get('code') == pending and not unverified:
                unverified = True
            else:
                raise DirectError('gold_codes_pending_action')
        elif row.get('stage') == 'code_rejected':
            if (row.get('code') != pending or row.get('error_code') != 1004):
                raise DirectError('gold_codes_receipt_order')
            done.append(pending)
            pending = None
    # The intact older host57 receipts include a now-retired code between bc007
    # and ycbc001. Its acknowledged/rejected history remains in the original log.
    normalized = [code for code in done if code != '感恩节']
    declared = rows[0].get('codes')
    sequence = CODES
    if isinstance(declared, list):
        planned = tuple(code for code in declared if code != '感恩节')
        if planned == CODES[:len(planned)]:
            sequence = CODES
        elif planned == COIN_CODES[:len(planned)]:
            sequence = COIN_CODES
        else:
            raise DirectError('gold_codes_receipt_order')
    if pending is not None or tuple(normalized) != sequence[:len(normalized)]:
        raise DirectError('gold_codes_pending_action')
    return normalized


async def balance(session: aiohttp.ClientSession, role_id: int, token: str) -> dict:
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
                data = json.loads(match.group(1))
                break
            except ValueError:
                pass
        if attempt < 2:
            await asyncio.sleep(0.4 * (attempt + 1))
    else:
        async with StarterClient(game_credentials(token, 'x')) as client:
            raw = await client.request('role_getroleinfo', ROLE_ARGS)
        role = raw.get('role', raw) if isinstance(raw, dict) else None
        if (not isinstance(role, dict) or number(role.get('roleId', role.get('id'))) != role_id
                or type(role.get('coin')) is not int or role['coin'] < 0
                or role.get('platformCoin') != 0 or role.get('rmb') != 0):
            raise DirectError('pay_page_shape')
        report('pay_balance_role_fallback', role_id=role_id, coin=role['coin'])
        return {'coin': role['coin'], 'platform_balance': '0.00'}
    if (data.get('goodsId') != PRODUCT_ID or data.get('kind') != 'activity'
            or data.get('amount') != '328.00'):
        raise DirectError('wrong_payment_product')
    coin, platform = data.get('coin'), data.get('balance')
    if type(coin) is not int or not isinstance(platform, str) or not re.fullmatch(r'\d+\.\d{2}', platform):
        raise DirectError('pay_balance_shape')
    return {'coin': coin, 'platform_balance': platform}


async def run(account: str, password: str, receipts: Path, codes: tuple[str, ...], *,
              allow_no_gold: bool = False) -> None:
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
        region = await official_gateway(session)
        await check_rules(session)
        login = await web_login(session, account, password, region)
        role_id, token = number(login.get('roleId')), login.get('roleToken')
        if not role_id or not isinstance(token, str):
            raise DirectError('role_not_verified')
        first = first_merge_receipt(receipts, account, role_id, allow_no_gold=allow_no_gold)
        async with StarterClient(game_credentials(token, 'x')) as client:
            await redeem_connected(session, client, account, receipts, role_id, token, first, codes)


async def redeem_connected(session, client, account, receipts, role_id, token, first, codes, *, native_balance=False):
    async def read_balance():
        if not native_balance:
            return await balance(session, role_id, token)
        role = client.native_role
        if (type(role.get('coin')) is not int or role['coin'] < 0
                or role.get('platformCoin') != 0 or role.get('rmb') != 0):
            raise DirectError('native_coin_balance_unverified')
        return {'coin': role['coin'], 'platform_balance': '0.00'}

    state = await snapshot(client, role_id)
    verify_assets(first, state, before_purchase=True)
    before_balance = await read_balance()
    file = receipts / account / 'direct-gold-codes.jsonl'
    done = completed_codes(file, account, role_id)
    if tuple(done) != codes[:len(done)]:
        raise DirectError('gold_codes_receipt_order')
    log = file.open('a' if file.exists() else 'x', encoding='utf-8')
    with log:
        event(log, account, 'redeem_resumed' if done else 'redeem_begin',
              role_id=role_id, codes=list(codes), balance=before_balance)
        for code in codes[len(done):]:
            event(log, account, 'code_submitted', code=code,
                  balance=before_balance, red_boxes=state['red_boxes'],
                  gold_boxes=state['gold_boxes'])
            try:
                reply = await client.request('system_claimcdkreward',
                                             {'key': code, 'platformType': 'h5'})
                after_state = await snapshot(client, role_id)
                after_balance = await read_balance()
            except GameError as exc:
                if exc.kind == 'rejected' and exc.code == 1004:
                    event(log, account, 'code_rejected', code=code,
                          error_code=exc.code)
                    raise
                event(log, account, 'code_unverified', code=code,
                      reason=exc.kind, error_code=exc.code)
                raise
            if (after_state['pets'] != state['pets']
                    or after_state['gold_boxes'] < state['gold_boxes']):
                event(log, account, 'code_unverified', code=code,
                      reason='gold_assets_changed')
                raise DirectError('gold_assets_changed')
            event(log, account, 'code_acknowledged', code=code,
                  reply_keys=sorted(reply) if isinstance(reply, dict) else [],
                  balance=after_balance, red_boxes=after_state['red_boxes'],
                  gold_boxes=after_state['gold_boxes'])
            state, before_balance = after_state, after_balance
        event(log, account, 'redeem_complete', role_id=role_id,
              codes=len(codes), balance=before_balance)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--receipts', type=Path, required=True)
    parser.add_argument('--pilot', action='store_true', help='Redeem only xwxy666')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{5,31}', args.account):
        parser.error('expected an explicit account')
    password = sys.stdin.readline().rstrip('\r\n')
    if not 6 <= len(password) <= 128:
        parser.error('expected password on stdin')
    try:
        asyncio.run(run(args.account, password, args.receipts,
                        CODES[:1] if args.pilot else CODES))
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
