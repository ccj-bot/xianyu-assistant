"""Personal refining targets and read-only progress, never execution commands.

Confirmed color order is white=1, green=2, blue=3, purple=4, orange=5,
red=6; QuenchAutoFilter compares colorId >= minColor. Zero disables the color
condition only when a numeric-ratio target is supplied. Unknown costs do not prevent saving a target
and do not authorize consumption. Runtime cost/inventory resolvers and the
automatic executor are not connected in this release.
"""
from __future__ import annotations

from collections.abc import Mapping
import math
import re


MAX_INTEGER = 2 ** 53 - 1
PROVIDERS = frozenset({'cs', 'wushuang', 'dream'})
POLICY_KEYS = frozenset({'heroId', 'part', 'targets', 'maxAttempts', 'materialBudget'})
POLICY_OPTIONS = frozenset({'preserveLocks', 'autoLock', 'delayMs', 'lockMaterialBudget'})
TARGET_KEYS = frozenset({'attrId', 'minColor', 'count'})
COST_KEYS = ('baseItemId', 'baseItemNum', 'lockItemId', 'lockItemNumPerLockedSlot')


class RefinePolicyError(ValueError):
    """Validation error whose text never includes supplied values or keys."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _integer(value, minimum=0, maximum=MAX_INTEGER):
    return type(value) is int and value >= minimum and (maximum is None or value <= maximum)


def _identity(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]*', value) is not None


def normalize_refine_policy(policy):
    """Validate the exact personal setting schema and return a strict copy.

    preserveLocks may be omitted or exactly True, allowing normalized settings
    to round-trip. No unlock, face switch, seed, price or command field is
    accepted. autoLock/delayMs/lockMaterialBudget are personal preview settings;
    minRatio is a 1..100 percent-of-maximum threshold, ANDed with any color floor.
    Attribute IDs are numbers selected from the provider's catalogue;
    this function does not guess or translate attribute names.
    """
    if not isinstance(policy, Mapping):
        raise RefinePolicyError('policy_object_required')
    keys = set(policy)
    if not POLICY_KEYS <= keys or keys - POLICY_KEYS - POLICY_OPTIONS:
        raise RefinePolicyError('policy_fields_invalid')
    if 'preserveLocks' in policy and policy['preserveLocks'] is not True:
        raise RefinePolicyError('locks_must_be_preserved')
    if not _identity(policy['heroId']):
        raise RefinePolicyError('hero_id_invalid')
    if not _integer(policy['part'], 1, 4):
        raise RefinePolicyError('part_invalid')
    if not _integer(policy['maxAttempts'], 1, 10000):
        raise RefinePolicyError('attempt_limit_invalid')
    if not _integer(policy['materialBudget'], 1):
        raise RefinePolicyError('material_budget_invalid')
    if 'autoLock' in policy and type(policy['autoLock']) is not bool:
        raise RefinePolicyError('auto_lock_invalid')
    if 'delayMs' in policy and not _integer(policy['delayMs'], 0, 10000):
        raise RefinePolicyError('delay_invalid')
    if 'lockMaterialBudget' in policy and not _integer(policy['lockMaterialBudget']):
        raise RefinePolicyError('lock_material_budget_invalid')
    if policy.get('autoLock') is True and 'lockMaterialBudget' not in policy:
        raise RefinePolicyError('lock_material_budget_required')
    raw_targets = policy['targets']
    if type(raw_targets) is not list or not 1 <= len(raw_targets) <= 5:
        raise RefinePolicyError('targets_invalid')
    targets, seen, total = [], set(), 0
    for target in raw_targets:
        if not isinstance(target, Mapping) or set(target) not in (TARGET_KEYS, TARGET_KEYS | {'minRatio'}):
            raise RefinePolicyError('target_fields_invalid')
        if not _integer(target['attrId'], 1, None):
            raise RefinePolicyError('attribute_id_invalid')
        if 'minRatio' in target and (type(target['minRatio']) not in (int, float)
                or not 1 <= target['minRatio'] <= 100 or not math.isfinite(target['minRatio'])):
            raise RefinePolicyError('minimum_ratio_invalid')
        if not _integer(target['minColor'], 0 if 'minRatio' in target else 1, 6):
            raise RefinePolicyError('minimum_color_invalid')
        if not _integer(target['count'], 1, 5):
            raise RefinePolicyError('target_count_invalid')
        if target['attrId'] in seen:
            raise RefinePolicyError('duplicate_attribute_target')
        seen.add(target['attrId'])
        total += target['count']
        if total > 5:
            raise RefinePolicyError('target_slots_exceed_five')
        targets.append({key: target[key] for key in ('attrId', 'minColor', 'count')})
        if 'minRatio' in target:
            targets[-1]['minRatio'] = target['minRatio']
    result = {'heroId': policy['heroId'], 'part': policy['part'], 'targets': targets,
            'maxAttempts': policy['maxAttempts'], 'materialBudget': policy['materialBudget'],
            'preserveLocks': True}
    for key in ('autoLock', 'delayMs', 'lockMaterialBudget'):
        if key in policy:
            result[key] = policy[key]
    return result


def preview_refine_policy(policy, refining_summary, items_summary, *, runtime_rules=None):
    """Inspect current quenches only; return executable=False and actions=[].

    Inputs are the allowlisted inspect_refining/inspect_items summaries for one
    freshly read role. The caller also binds saved settings to account/server/
    equipId. quenches2 is a reverse face and is never a replacement candidate.

    Optional runtime_rules may display a strictly shaped current configured
    cost: provider,current,baseItemId,baseItemNum,lockItemId,
    lockItemNumPerLockedSlot. Even this is not an availability/expiry/free-use
    resolver or permission to consume. No attempt estimate is manufactured.
    """
    normalized = normalize_refine_policy(policy)
    result = {'policy': normalized, 'preserveLocks': True, 'saveAllowed': True,
        'previewOnly': True, 'executable': False, 'actions': [], 'status': 'blocked',
        'goalSatisfied': None, 'targetProgress': [],
        'equipment': {'heroId': normalized['heroId'], 'part': normalized['part'],
            'equipId': None, 'curQuenchId': None, 'slotCount': None,
            'lockedCount': None, 'unlockedCount': None},
        'material': {'budget': normalized['materialBudget'], 'rulesStatus': 'unverified',
            'lockBudget': normalized.get('lockMaterialBudget'),
            'configuredCost': None, 'observedBaseQuantity': None,
            'observedLockQuantity': None, 'availableQuantity': None,
            'estimatedAttempts': None},
        'lockPreview': {'autoLock': normalized.get('autoLock', False),
            'candidateSlots': [], 'readOnly': True},
        'blocked': [],
        'message': '未知当前消耗规则仍可保存个人目标；预览不授权消耗材料。'}

    def block(code):
        if code not in result['blocked']:
            result['blocked'].append(code)

    refining = refining_summary if isinstance(refining_summary, Mapping) else {}
    items = items_summary if isinstance(items_summary, Mapping) else {}
    provider = refining.get('provider')
    provider_known = isinstance(provider, str) and provider in PROVIDERS
    identity_known = (provider_known and _identity(refining.get('roleId'))
                      and _identity(items.get('roleId')))
    snapshots_aligned = (identity_known and items.get('provider') == provider
                         and items['roleId'] == refining['roleId'])
    if not identity_known:
        block('snapshot_identity_unverified')
    elif items.get('provider') != provider or items['roleId'] != refining['roleId']:
        block('snapshot_identity_mismatch')
    if refining.get('readOnly') is not True or items.get('readOnly') is not True:
        block('snapshot_source_unverified')
    limits = refining.get('limits')
    if not isinstance(limits, Mapping) or limits.get('truncated') is not False:
        block('refining_snapshot_incomplete')

    rows = refining.get('rows')
    matches = []
    if type(rows) is list and len(rows) <= 1024:
        matches = [r for r in rows if isinstance(r, Mapping)
                   and r.get('heroId') == normalized['heroId']
                   and type(r.get('part')) is int and r['part'] == normalized['part']]
    else:
        block('refining_rows_unverified')
    row = matches[0] if len(matches) == 1 else None
    if not matches:
        block('equipment_not_observed')
    elif len(matches) != 1:
        block('equipment_identity_ambiguous')

    slots = None
    if row is not None:
        equip = result['equipment']
        if _integer(row.get('equipId'), 1):
            equip['equipId'] = row['equipId']
        else:
            block('equipment_identity_unverified')
        if _integer(row.get('curQuenchId'), 0, 1):
            equip['curQuenchId'] = row['curQuenchId']
        else:
            block('current_face_unverified')
        if row.get('status') != 'known' or row.get('unknownFields') != []:
            block('equipment_fields_incomplete')
        values = row.get('quenches')
        current_known = (type(values) is list and len(values) <= 5
                         and row.get('quenchesStatus') == 'known'
                         and _integer(row.get('slotCount'), 0, 5)
                         and row['slotCount'] == len(values))
        parsed, seen = [], set()
        if current_known:
            for value in values:
                if not isinstance(value, Mapping):
                    current_known = False
                    break
                slot = value.get('slot')
                number = value.get('attrNum')
                if (not _integer(slot, 1, 5) or slot in seen
                        or not _integer(value.get('colorId'), 0, 6)
                        or not _integer(value.get('attrId'), 0)
                        or type(value.get('isLocked')) is not bool
                        or type(number) not in (int, float)
                        or number < 0 or number > MAX_INTEGER or not math.isfinite(number)
                        or not _integer(value.get('allAttrNum'))):
                    current_known = False
                    break
                seen.add(slot)
                parsed.append({key: value[key] for key in
                    ('slot', 'colorId', 'attrId', 'isLocked', 'attrNum', 'allAttrNum')})
        if current_known:
            slots = parsed
            equip['slotCount'] = len(parsed)
            locked_count = sum(s['isLocked'] for s in parsed)
            if (_integer(row.get('lockedCount'), 0, 5)
                    and row['lockedCount'] == locked_count):
                equip['lockedCount'] = locked_count
                equip['unlockedCount'] = len(parsed) - locked_count
            else:
                block('lock_count_unverified')
                slots = None
            if not parsed or not any(s['colorId'] > 0 and s['attrId'] > 0 for s in parsed):
                block('usable_refining_slots_missing')
        else:
            block('current_attributes_unverified')

    for target in normalized['targets']:
        matched = locked_matched = None
        ratio_known = 'minRatio' not in target or provider in ('cs', 'wushuang')
        if not ratio_known:
            block('ratio_scale_unverified')
        if slots is not None and ratio_known:
            matching = [s for s in slots if s['attrId'] == target['attrId']
                        and s['colorId'] > 0 and s['colorId'] >= target['minColor']
                        and ('minRatio' not in target or
                             (s['allAttrNum']/1000 if s['allAttrNum']>0 else s['attrNum']) >= target['minRatio'])]
            matched = len(matching)
            locked_matched = sum(s['isLocked'] for s in matching)
            if normalized.get('autoLock'):
                needed = max(0, target['count'] - locked_matched)
                result['lockPreview']['candidateSlots'].extend(
                    [s['slot'] for s in sorted(matching, key=lambda s:s['slot'])
                     if not s['isLocked']][:needed])
        result['targetProgress'].append({'attrId': target['attrId'],
            'minColor': target['minColor'], 'required': target['count'],
            'matched': matched, 'lockedMatched': locked_matched,
            'remaining': None if matched is None else max(0, target['count'] - matched),
            'satisfied': None if matched is None else matched >= target['count']})
        if 'minRatio' in target:
            result['targetProgress'][-1]['minRatio'] = target['minRatio']
    if slots is not None:
        known = all(p['satisfied'] is not None for p in result['targetProgress'])
        result['goalSatisfied'] = all(p['satisfied'] for p in result['targetProgress']) if known else None
        if sum(t['count'] for t in normalized['targets']) > len(slots):
            block('target_slot_count_exceeds_available')
        needed_unlocked = sum(max(0, p['required'] - p['lockedMatched'])
                              for p in result['targetProgress']) if known else None
        if needed_unlocked is not None and needed_unlocked > result['equipment']['unlockedCount']:
            block('preserved_locks_prevent_targets')
        if not result['goalSatisfied'] and result['equipment']['unlockedCount'] == 0:
            block('no_unlocked_refining_slots')
        if result['goalSatisfied'] is not False:
            result['lockPreview']['candidateSlots'] = []

    runtime_keys = frozenset({'provider', 'current', *COST_KEYS})
    cost_known = (isinstance(runtime_rules, Mapping) and set(runtime_rules) == runtime_keys
                  and runtime_rules.get('provider') == provider
                  and provider_known and runtime_rules.get('current') is True
                  and all(_integer(runtime_rules.get(key), 1 if key.endswith('Id') else 0)
                          for key in COST_KEYS))
    if cost_known:
        result['material']['rulesStatus'] = 'configured'
        result['material']['configuredCost'] = {key: runtime_rules[key] for key in COST_KEYS}
    else:
        block('current_cost_rules_unverified')

    sources = items.get('sources')
    item_source = sources.get('items') if isinstance(sources, Mapping) else None
    item_rows = items.get('items')
    inventory_known = (snapshots_aligned and items.get('readOnly') is True
                       and isinstance(item_source, Mapping) and item_source.get('state') == 'ok'
                       and type(item_rows) is list and len(item_rows) <= 5000)
    if not inventory_known:
        block('material_inventory_unverified')
    if cost_known and inventory_known:
        for cost_key, output in (('baseItemId', 'observedBaseQuantity'),
                                 ('lockItemId', 'observedLockQuantity')):
            observed = [v for v in item_rows if isinstance(v, Mapping)
                        and type(v.get('itemId')) is int
                        and v['itemId'] == runtime_rules[cost_key]]
            if (len(observed) == 1 and observed[0].get('quantityState') == 'known'
                    and observed[0].get('status') == 'ok'
                    and _integer(observed[0].get('quantity'))):
                result['material'][output] = observed[0]['quantity']
            else:
                block('material_quantity_unverified')
    # Raw role.items strips expiry ext and does not establish free-use rules.
    # Displayed configured unit prices and raw quantities never become usable
    # inventory, an attempt estimate, a command, or consumption authorization.
    block('material_availability_and_free_uses_unverified')
    block('automatic_refining_not_connected')
    if not snapshots_aligned:
        result['lockPreview']['candidateSlots'] = []
    return result
