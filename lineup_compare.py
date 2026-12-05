"""Pure comparison of observed lineups and local previews.

Missing slots and null fields never mean an item was removed. Only an explicit
``slotState=empty`` is a known empty battle position. Legacy previews without
that marker remain readable, with null hero IDs treated as unknown.
"""
from collections.abc import Mapping
from copy import deepcopy

FIELDS = ('heroId', 'artifactId', 'pearlId', 'toyId', 'skillBallId', 'equipmentIds')


def _slots(value):
    rows = value.get('slots') if isinstance(value, Mapping) else None
    if not isinstance(rows, list):
        return {}
    result = {}
    duplicates = set()
    for row in rows:
        if not isinstance(row, Mapping) or type(row.get('position')) is not int:
            continue
        position = row['position']
        if not 1 <= position <= 5:
            continue
        if position in result:
            duplicates.add(position)
        else:
            result[position] = row
    for position in duplicates:
        result[position] = None
    return result


def _side(rows, position):
    if position not in rows:
        return {'state': 'not_returned', 'fields': {field: None for field in FIELDS}}
    row = rows[position]
    if row is None:
        state = 'unknown'
    elif row.get('slotState') == 'empty' and row.get('heroId') is None:
        state = 'empty'
    elif row.get('heroId') is not None:
        state = 'occupied'
    else:
        state = 'unknown'
    fields = {field: deepcopy(row.get(field)) if row else None for field in FIELDS}
    return {'state': state, 'fields': fields}


def compare_lineups(current, preview):
    """Compare five fixed positions without inferring missing observations."""
    current_rows = {} if isinstance(current, Mapping) and current.get('status') == 'unknown' else _slots(current)
    saved_rows = _slots(preview)
    result = []
    for position in range(1, 6):
        observed, saved = _side(current_rows, position), _side(saved_rows, position)
        uncertain = {'not_returned', 'unknown'}
        fields = {}
        for field in FIELDS:
            left, right = observed['fields'][field], saved['fields'][field]
            status = 'unknown'
            if observed['state'] == saved['state'] == 'occupied' and left is not None and right is not None:
                # The parser's equipmentIds list carries no part ordering.
                equal = sorted(left) == sorted(right) if field == 'equipmentIds' and isinstance(left, list) and isinstance(right, list) else left == right
                status = 'same' if equal else 'changed'
            fields[field] = {'status': status, 'current': left, 'preview': right}
        if observed['state'] in uncertain or saved['state'] in uncertain:
            status = 'unknown'
        elif observed['state'] != saved['state']:
            status = 'changed'
        elif observed['state'] == 'empty':
            status = 'same'
        elif any(value['status'] == 'changed' for value in fields.values()):
            status = 'changed'
        elif any(value['status'] == 'unknown' for value in fields.values()):
            status = 'partial'
        else:
            status = 'same'
        result.append({'position': position, 'status': status, 'current': observed,
                       'preview': saved, 'fields': fields})
    return {'readOnly': True, 'slots': result,
            'changedSlots': [row['position'] for row in result if row['status'] == 'changed'],
            'unknownSlots': [row['position'] for row in result if row['status'] in ('unknown', 'partial')],
            'scope': '仅比较本地预览与当前返回值；未返回及未知字段不推断为移除'}
