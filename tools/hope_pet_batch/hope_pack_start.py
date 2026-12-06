"""Evidence shared by the first 328 pack routes."""
from __future__ import annotations

import json
from pathlib import Path

from hope_direct import DirectError
from hope_starter import GOLD_IDS

FIRST_GOLD = 'first_merge_gold'
FIRST_NO_GOLD = 'first_merge_no_gold'


def last(file: Path) -> dict:
    if not file.is_file():
        return {}
    with file.open('rb') as source:
        source.seek(0, 2)
        position = source.tell()
        data = b''
        while position:
            size = min(8192, position)
            position -= size
            source.seek(position)
            data = source.read(size) + data
            stripped = data.rstrip(b'\r\n')
            if b'\n' in stripped or position == 0:
                return json.loads(stripped.rsplit(b'\n', 1)[-1]) if stripped else {}
    return {}


def first_merge_receipt(root: Path, account: str, role_id: int, *,
                        allow_no_gold: bool = False) -> dict:
    result = last(root / account / 'direct-first-merge.jsonl')
    gold = result.get('gold')
    if (type(role_id) is not int or role_id <= 0 or result.get('account') != account
            or result.get('role_id') != role_id or not isinstance(gold, list)):
        raise DirectError('first_merge_not_verified')
    if result.get('stage') == FIRST_GOLD and len(gold) == 1:
        pet = gold[0]
        if isinstance(pet, dict) and pet.get('petId') in GOLD_IDS and pet.get('uId'):
            return result
    if allow_no_gold and result.get('stage') == FIRST_NO_GOLD and not gold:
        return result
    raise DirectError('first_merge_route_not_verified')


def verify_assets(first: dict, state: dict, *, before_purchase: bool = False) -> None:
    """Protect the original gold pet and require the gift egg on no-gold trials."""
    gold = {str(p['uId']): p['petId'] for p in state['pets'].values()
            if p['petId'] in GOLD_IDS}
    initial = {str(p['uId']): p['petId'] for p in first['gold']}
    if (any(gold.get(uid) != pet for uid, pet in initial.items())
            or (before_purchase and not initial and gold)
            or state.get('gold_boxes') != 1):
        raise DirectError('protected_start_assets_changed')


def pack_gold_delta(folder: Path, first: dict, purchase: dict, harvest: dict) -> int | None:
    """Count verified gold merges from the completed first pack."""
    role = first.get('role_id')
    name = folder.name
    after = harvest.get('after', {})
    if (first.get('stage') not in (FIRST_GOLD, FIRST_NO_GOLD)
            or first.get('account') != name or type(role) is not int or role <= 0
            or purchase.get('account') != name or purchase.get('role_id') != role
            or purchase.get('stage') != 'purchase_verified' or purchase.get('round', 1) != 1
            or purchase.get('coin_spent') != 328 or purchase.get('after', {}).get('buy_count') != 1
            or harvest.get('account') != name or harvest.get('role_id', role) != role
            or harvest.get('stage') != 'harvest_complete' or after.get('eggs') != 0):
        return None
    start_gold = int(first['stage'] == FIRST_GOLD)
    total = after.get('gold_count')
    if type(total) is not int or total < start_gold:
        return None
    pets = after.get('pets', {})
    if not isinstance(pets, dict) or sum(isinstance(p, dict) and p.get('color') == 7
                                        for p in pets.values()) != total:
        return None
    gold_merges = 0
    begins = 0
    path = folder / 'direct-328-harvest.jsonl'
    with path.open(encoding='utf8') as log:
        for line in log:
            row = json.loads(line)
            if row.get('account') != name:
                return None
            if row.get('stage') == 'harvest_begin':
                if row.get('role_id') != role or row.get('round', 1) != 1:
                    return None
                if not begins and row.get('before', {}).get('gold_count') != start_gold:
                    return None
                begins += 1
            result = row.get('result')
            if (row.get('stage') == 'action_verified' and row.get('step') == 'merge'
                    and isinstance(result, dict) and result.get('petId') in GOLD_IDS
                    and result.get('color') == 7):
                gold_merges += 1
    if not begins or gold_merges != total - start_gold:
        return None
    return gold_merges
