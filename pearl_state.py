"""Bounded, pure observations of fixed pearl attributes and a temporary slot.

CS, WS and current Dream generated schemas were checked independently. This
module reads only a complete role snapshot and never uses transport or config.
GDPearl.locked is observed; equipment-only GDQuench.isLocked is not a pearl slot
field and is deliberately not inferred. Temporary data is never made effective.
"""
from collections import Counter
from collections.abc import Mapping
from itertools import islice
import math

PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
MAX_INT = 2 ** 53 - 1
MAX_PEARLS = 1024
MAX_HEROES = 256
MAX_SLOTS = 3
MAX_ISSUES = 2048


def _uint(value):
    return value if type(value) is int and 0 <= value <= MAX_INT else None


def _key(value, *, zero=False):
    if (isinstance(value, str) and len(value) <= 16 and value.isascii()
            and value.isdigit() and str(int(value)) == value):
        value = int(value)
    number = _uint(value)
    return number if number is not None and (zero or number > 0) else None


def _attribute_number(value):
    if type(value) not in (int, float) or not 0 <= value <= MAX_INT:
        return None
    return value if math.isfinite(value) else None


def inspect_pearls(role_body, *, provider):
    """Return allowlisted JSON-safe state from a full role or {'role': role}.

    Malformed rows/fields stay locally unknown. Missing maps are None; present
    empty maps are []. Map keys can supply an omitted instance/hero identity,
    but conflicting identities and duplicate numeric keys are never selected.
    Equipped hero IDs are observed references, with a separate completeness
    flag: an incomplete [] cannot prove that the pearl is unequipped.
    """
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError('unsupported_provider')
    result = {'provider': provider, 'roleId': None, 'readOnly': True,
        'status': 'unavailable', 'pearls': None, 'equipment': None,
        'sources': {}, 'issues': [], 'limits': {'maxPearls': MAX_PEARLS,
            'maxHeroes': MAX_HEROES, 'maxSlotsPerPearl': MAX_SLOTS, 'truncated': False},
        'notes': ['tmpSlot_is_not_effective', 'slot_isLocked_not_declared',
                  'attribute_percentages_require_provider_config']}

    def issue(source, reason, index=None, field=None):
        if len(result['issues']) < MAX_ISSUES:
            value = {'source': source, 'reason': reason}
            if index is not None:
                value['entryIndex'] = index
            if field is not None:
                value['field'] = field
            result['issues'].append(value)

    role = role_body.get('role', role_body) if isinstance(role_body, Mapping) else None
    if not isinstance(role, Mapping):
        role = {}
        issue('role', 'role_missing_or_invalid')
    identity = _key(role.get('roleId'))
    if identity is None:
        issue('role', 'role_identity_unverified')
    else:
        result['roleId'] = str(identity)

    def read_map(parent, field, limit, source, index=None):
        if field not in parent:
            issue(source, 'source_missing', index, field)
            return None, 'missing'
        raw = parent[field]
        if not isinstance(raw, Mapping):
            issue(source, 'source_invalid', index, field)
            return None, 'invalid'
        state = 'truncated' if len(raw) > limit else 'ok'
        if state == 'truncated':
            result['limits']['truncated'] = True
            issue(source, 'source_truncated', index, field)
        return raw, state

    def rows(raw, limit, source):
        # Bound all key/value inspection as well as output. If unscanned input
        # remains, source completeness is already explicitly false.
        selected = list(islice(raw.items(), limit))
        identities = [_key(key) for key, _ in selected]
        counts = Counter(identities)
        for index, ((_, value), number) in enumerate(zip(selected, identities)):
            if number is None or counts[number] != 1:
                issue(source, 'entry_key_invalid_or_ambiguous', index)
                yield index, None, None
            elif not isinstance(value, Mapping):
                issue(source, 'entry_invalid', index)
                yield index, number, None
            else:
                yield index, number, value

    def number(row, field, source, index, unknown, *, attribute=False):
        value = (_attribute_number if attribute else _uint)(row.get(field))
        if value is None:
            unknown.append(field)
            issue(source, 'field_missing' if field not in row else 'field_invalid', index, field)
        return value

    def identity_field(row, field, key, source, index, unknown):
        value = _key(row[field]) if field in row else key
        if value is None or value != key:
            unknown.append(field)
            issue(source, 'identity_unverified', index, field)
            return None
        return str(value)

    def slot(row, source, index, *, position=None):
        unknown = []
        out = {field: number(row, field, source, index, unknown,
                             attribute=field == 'attrNum')
               for field in ('colorId', 'attrId', 'attrNum')}
        if position is not None:
            out['slot'] = position
        out.update(status='partial' if unknown else 'ok', unknownFields=unknown)
        return out

    pearl_raw, pearl_state = read_map(role, 'pearlMap', MAX_PEARLS, 'pearlMap')
    hero_raw, hero_state = read_map(role, 'heroes', MAX_HEROES, 'heroes')
    for name, raw, state in (('pearlMap', pearl_raw, pearl_state), ('heroes', hero_raw, hero_state)):
        result['sources'][name] = {'state': state, 'entryCount': None if raw is None else len(raw)}

    if pearl_raw is not None:
        result['pearls'] = []
        for index, key, row in rows(pearl_raw, MAX_PEARLS, 'pearlMap'):
            if row is None:
                continue
            unknown = []
            out = {'pearlId': identity_field(row, 'pearlId', key, 'pearlMap', index, unknown),
                'artifactId': number(row, 'artifactId', 'pearlMap', index, unknown),
                'skillId': number(row, 'skillId', 'pearlMap', index, unknown), 'locked': None}
            if type(row.get('locked')) is bool:
                out['locked'] = row['locked']
            else:
                unknown.append('locked')
                issue('pearlMap', 'field_missing' if 'locked' not in row else 'field_invalid', index, 'locked')
            slots_raw, slots_state = read_map(row, 'slotMap', MAX_SLOTS, 'slotMap', index)
            out['slotMap'] = None if slots_raw is None else []
            if slots_raw is not None:
                for slot_index, position, fixed in rows(slots_raw, MAX_SLOTS, 'slotMap'):
                    if fixed is None or not 1 <= position <= MAX_SLOTS:
                        if fixed is not None:
                            issue('slotMap', 'slot_out_of_range', slot_index)
                        slots_state = 'partial' if slots_state == 'ok' else slots_state
                        continue
                    observed = slot(fixed, 'slotMap', slot_index, position=position)
                    out['slotMap'].append(observed)
                    if observed['status'] != 'ok' and slots_state == 'ok':
                        slots_state = 'partial'
                out['slotMap'].sort(key=lambda entry: entry['slot'])
            out['slotMapStatus'] = slots_state
            if slots_state != 'ok':
                unknown.append('slotMap')

            out['tmpSlot'] = None
            if 'tmpSlot' not in row:
                temporary_state = 'missing'
            elif not isinstance(row['tmpSlot'], Mapping):
                temporary_state = 'invalid'
            else:
                out['tmpSlot'] = slot(row['tmpSlot'], 'tmpSlot', index)
                temporary_state = out['tmpSlot']['status']
            if temporary_state in ('missing', 'invalid'):
                issue('tmpSlot', 'source_' + temporary_state, index)
            if temporary_state != 'ok':
                unknown.append('tmpSlot')
            temp_id = None if out['tmpSlot'] is None else out['tmpSlot']['attrId']
            out.update(tmpSlotStatus=temporary_state, tmpSlotEffective=False,
                hasTemporaryAttribute=None if temp_id is None else temp_id > 0,
                equippedHeroIds=None, equippedHeroIdsComplete=False, relationshipStatus='unavailable',
                status='partial' if unknown else 'ok', unknownFields=unknown)
            result['pearls'].append(out)

    references = {}
    relation_complete = hero_state == 'ok' and pearl_state == 'ok'
    if hero_raw is not None:
        result['equipment'] = []
        for index, key, row in rows(hero_raw, MAX_HEROES, 'heroes'):
            if row is None:
                relation_complete = False
                continue
            unknown = []
            hero_id = identity_field(row, 'heroId', key, 'heroes', index, unknown)
            pearl_id = (-1 if provider=='dianfeng' and type(row.get('pearlId')) is int
                        and row['pearlId']==-1 else _key(row.get('pearlId'), zero=True))
            if pearl_id is None:
                unknown.append('pearlId')
                issue('heroes', 'field_missing' if 'pearlId' not in row else 'field_invalid', index, 'pearlId')
            # CS/WS use the observed -1 sentinel for an unequipped hero; Dream
            # has independently confirmed 0. Do not generalize other negatives.
            if provider in ('cs', 'wushuang') and type(row.get('artifactId')) is int and row['artifactId'] == -1:
                artifact_id = -1
            else:
                artifact_id = number(row, 'artifactId', 'heroes', index, unknown)
            out = {'heroId': hero_id, 'artifactId': artifact_id,
                'pearlId': None if pearl_id is None else str(pearl_id),
                'status': 'partial' if unknown else 'ok', 'unknownFields': unknown}
            result['equipment'].append(out)
            if hero_id is None or pearl_id is None:
                relation_complete = False
            elif pearl_id > 0:
                references.setdefault(str(pearl_id), []).append(out)

    pearl_by_id = {row['pearlId']: row for row in result['pearls'] or [] if row['pearlId'] is not None}
    for pearl in result['pearls'] or []:
        if result['equipment'] is None or pearl['pearlId'] is None:
            continue
        equipment = references.get(pearl['pearlId'], [])
        pearl['equippedHeroIds'] = [entry['heroId'] for entry in equipment]
        complete = relation_complete
        state = 'known' if complete else 'partial'
        if len(equipment) > 1 or any(
                entry['artifactId'] is not None and pearl['artifactId'] is not None
                and entry['artifactId'] != pearl['artifactId'] for entry in equipment):
            state, complete = 'conflict', False
            issue('relationships', 'pearl_equipment_conflict')
        elif equipment and (pearl['artifactId'] is None or any(entry['artifactId'] is None for entry in equipment)):
            state, complete = 'partial', False
        pearl.update(equippedHeroIdsComplete=complete, relationshipStatus=state)
    if pearl_state == 'ok':
        for identity in references:
            if identity not in pearl_by_id:
                issue('relationships', 'referenced_pearl_not_observed')
    known_source = pearl_raw is not None or hero_raw is not None
    result['status'] = ('partial' if result['issues'] else 'ok') if known_source else 'unavailable'
    return result
