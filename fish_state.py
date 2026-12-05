"""Pure, allowlisted fish/Artifact observations from a complete role snapshot.

No transport, configuration lookup, mutation or cost calculation lives here.
Missing wire fields stay unknown. Item IDs and claimed book stars do not imply
an owned fish's star or that any synthesis/upgrade is currently affordable.
"""
from __future__ import annotations

from collections.abc import Mapping


PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
SOURCE_FIELDS = ('heroes', 'items', 'artifactBooks', 'artifactBook', 'pearlMap')


class FishDataError(ValueError):
    """A controlled error code, never the supplied body or its values."""

    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


def _provider(provider):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise FishDataError('unsupported_provider')
    return provider


def _map(value, path):
    if not isinstance(value, Mapping):
        raise FishDataError(path + '.shape')
    return value


def _id(value, path):
    if type(value) is int and value > 0:
        return str(value)
    if (isinstance(value, str) and value.isascii() and value.isdigit()
            and int(value) > 0 and str(int(value)) == value):
        return value
    raise FishDataError(path + '.identity')


def _uint(value, path):
    if type(value) is not int or value < 0:
        raise FishDataError(path + '.number')
    return value


def _rows(value, path):
    result = {}
    for key, row in _map(value, path).items():
        key = _id(key, path)
        if key in result:
            raise FishDataError(path + '.duplicate_identity')
        result[key] = row
    return sorted(result.items(), key=lambda pair: int(pair[0]))


def probe_plan(provider):
    """No extra fish RPC is required after SessionHub obtains the full role.

    This intentionally does not request an enter/init, lottery, book claim,
    equipment change or synthetic action under a read-only name.
    """
    _provider(provider)
    return []


def inspect_fish(role_body, *, provider):
    """Return only JSON-safe observations; accept {'role': role} or role itself.

    Supply the complete role_getroleinfo body, never a SyncResp delta. Present
    empty maps produce []; missing maps produce None. Inventory is limited to
    IDs explicitly referenced by books, equipment or pearl instances; without
    provider configuration it cannot identify every fish item in role.items.
    """
    provider = _provider(provider)
    body = _map(role_body, 'role')
    role = _map(body['role'] if 'role' in body else body, 'role')
    role_id = _id(role.get('roleId'), 'role')
    missing = []
    source_fields = {}
    source = {}
    for field in SOURCE_FIELDS:
        if field not in role:
            source_fields[field] = 'missing'
            source[field] = None
            missing.append('role.' + field)
        else:
            source_fields[field] = 'present'
            source[field] = _rows(role[field], 'role.' + field)

    def uint(row, field, path):
        if field not in row or row[field] is None:
            missing.append(path + '.' + field)
            return None
        return _uint(row[field], path + '.' + field)

    def identity(row, field, key, path):
        if field in row and _id(row[field], path) != key:
            raise FishDataError(path + '.identity_mismatch')

    references = {}

    def reference(item_id, kind):
        if item_id is not None and item_id > 0:
            references.setdefault(item_id, set()).add(kind)

    books = None if source['artifactBooks'] is None else []
    for key, raw in source['artifactBooks'] or []:
        path = 'role.artifactBooks.' + key
        row = _map(raw, path)
        item_id = uint(row, 'artifactId', path)
        books.append({'book_id': key, 'artifact_item_id': item_id,
                      'claimed_star': uint(row, 'claimedStar', path), 'fish_star': None})
        reference(item_id, 'books')

    equipment = None if source['heroes'] is None else []
    for key, raw in source['heroes'] or []:
        path = 'role.heroes.' + key
        row = _map(raw, path)
        identity(row, 'heroId', key, path)
        # CS/WS complete role snapshots use -1 for an unequipped hero.
        # Preserve this exact observed sentinel; all other numeric fields and
        # negative values retain their existing strict validation.
        item_id = (-1 if provider in ('cs', 'wushuang')
                   and type(row.get('artifactId')) is int and row['artifactId'] == -1
                   else uint(row, 'artifactId', path))
        pearl_id = (-1 if provider=='dianfeng' and type(row.get('pearlId')) is int
                    and row['pearlId']==-1 else uint(row, 'pearlId', path))
        equipment.append({'hero_id': key, 'artifact_item_id': item_id,
                          'pearl_id': None if pearl_id is None else str(pearl_id),
                          'has_fish': None if item_id is None else item_id > 0})
        reference(item_id, 'equipment')

    pearls = None if source['pearlMap'] is None else []
    for key, raw in source['pearlMap'] or []:
        path = 'role.pearlMap.' + key
        row = _map(raw, path)
        identity(row, 'pearlId', key, path)
        item_id = uint(row, 'artifactId', path)
        if 'locked' not in row or row['locked'] is None:
            locked = None
            missing.append(path + '.locked')
        else:
            locked = row['locked']
            if type(locked) is not bool:
                raise FishDataError(path + '.locked.boolean')
        pearls.append({'pearl_id': key, 'artifact_item_id': item_id,
                       'skill_id': uint(row, 'skillId', path), 'locked': locked,
                       'equipped_hero_ids': None})
        reference(item_id, 'pearls')

    legacy_book = None if source['artifactBook'] is None else []
    for key, value in source['artifactBook'] or []:
        if type(value) is not int:
            raise FishDataError('role.artifactBook.value.number')
        # This old numeric map is not the plural GDArtifactBook structure.
        legacy_book.append({'id': key, 'value': value})

    warnings = ['fish_inventory_requires_provider_config',
                'star_and_cost_require_current_provider_config']
    relation_known = (equipment is not None
                      and all(e['pearl_id'] is not None for e in equipment))
    equipped_by_pearl = {}
    for row in equipment or []:
        if row['pearl_id'] not in (None, '0', '-1'):
            equipped_by_pearl.setdefault(row['pearl_id'], []).append(row['hero_id'])
            if row['artifact_item_id'] in (None, 0):
                relation_known = False
                warnings.append('equipped_pearl_without_known_fish')
    if any(len(ids) > 1 for ids in equipped_by_pearl.values()):
        relation_known = False
        warnings.append('pearl_referenced_by_multiple_heroes')
    pearl_by_id = {p['pearl_id']: p for p in pearls or []}
    for row in equipment or []:
        key = row['pearl_id']
        if key not in (None, '0', '-1') and pearls is not None:
            if key not in pearl_by_id:
                relation_known = False
                warnings.append('equipped_pearl_missing_from_map')
            elif row['artifact_item_id'] != pearl_by_id[key]['artifact_item_id']:
                relation_known = False
                warnings.append('equipped_fish_pearl_mismatch')
    for pearl in pearls or []:
        if relation_known:
            pearl['equipped_hero_ids'] = list(equipped_by_pearl.get(pearl['pearl_id'], []))
    pearl_counts_known = (relation_known and pearls is not None
                         and all(p['artifact_item_id'] not in (None, 0) for p in pearls))

    items = None if source['items'] is None else {}
    for key, raw in source['items'] or []:
        path = 'role.items.' + key
        row = _map(raw, path)
        identity(row, 'itemId', key, path)
        # Validate quantities without projecting arbitrary item fields or ext.
        if 'quantity' in row and row['quantity'] is not None:
            _uint(row['quantity'], path + '.quantity')
        items[int(key)] = row
    inventory = None if items is None else []
    for item_id in sorted(references):
        if items is None:
            break
        item = items.get(item_id)
        quantity = None
        if item is not None:
            quantity = uint(item, 'quantity', 'role.items.' + str(item_id))
        unequipped = None
        plain = None
        if pearl_counts_known:
            unequipped = sum(p['artifact_item_id'] == item_id and not p['equipped_hero_ids']
                             for p in pearls)
            if quantity is not None:
                if quantity < unequipped:
                    warnings.append('bag_quantity_below_unequipped_pearl_count')
                else:
                    plain = quantity - unequipped
        inventory.append({'item_id': item_id, 'quantity': quantity,
                          'bag_entry_present': item is not None,
                          'referenced_by': sorted(references[item_id]),
                          'unequipped_pearl_count': unequipped, 'plain_quantity': plain,
                          'fish_star': None})

    return {'provider': provider, 'role_id': role_id, 'read_only': True,
            'source_fields': source_fields, 'missing_fields': sorted(set(missing)),
            'books': books, 'equipment': equipment, 'pearls': pearls,
            'inventory': inventory, 'legacy_book': legacy_book,
            'inventory_scope': 'referenced_item_ids_only', 'fish_inventory_complete': False,
            'warnings': sorted(set(warnings))}
