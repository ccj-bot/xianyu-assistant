"""Pure native inventory-growth planning and receipt/fresh-role reconciliation.

The caller owns authentication, serial writes, durable intents and fresh role
reads. No work script or account-specific data is imported here.
"""
from copy import deepcopy

from bootstrap_client import TANKS, validate_growth_command


TARGET_POWER = 8_000_000_000


class GrowthStateError(ValueError):
    """A safe, user-readable stop reason without raw server data."""


def _number(value, minimum=0):
    if type(value) is not int or value < minimum or value > 2 ** 53 - 1:
        raise GrowthStateError('养成状态或消耗配置不完整，请刷新后重试')
    return value


def _mapping(value):
    if type(value) is not dict:
        raise GrowthStateError('养成状态字段不完整，请刷新后重试')
    return value


def _id(value):
    if type(value) is int:
        return str(_number(value, 1))
    if type(value) is str and value.isascii() and value.isdecimal() and str(int(value)) == value:
        return str(_number(int(value), 1))
    raise GrowthStateError('角色身份不完整，请刷新后重试')


def _entries(value):
    result = {}
    for key, row in _mapping(value).items():
        if type(key) not in (str, int) or isinstance(key, bool):
            raise GrowthStateError('养成状态编号无效，请刷新后重试')
        normalized = str(key)
        if normalized in result:
            raise GrowthStateError('养成状态编号重复，请刷新后重试')
        result[normalized] = row
    return result


def _snapshot(role):
    """Project authoritative full-role state; absent inventory instances are empty.

    A missing inventory map, quantity, hero field or equipment part is unknown
    and raises. Only absence of an ID in an existing complete map means zero.
    """
    role = _mapping(role)
    lord = _mapping(role.get('lord'))
    items = {key: _number(_mapping(row).get('quantity'))
             for key, row in _entries(role.get('items')).items()}
    heroes = {}
    for key, row in _entries(role.get('heroes')).items():
        if key not in {str(h) for h in TANKS}:
            continue
        row = _mapping(row)
        equipment = _entries(row.get('equipment'))
        if set(equipment) != {'1', '2', '3', '4'}:
            raise GrowthStateError('装备部位状态不完整，请刷新后重试')
        heroes[key] = {field: _number(row.get(field), 1 if field == 'level' else 0)
                       for field in ('level', 'order', 'star')}
        heroes[key]['equipment'] = {k: _number(_mapping(v).get('level'), 1)
                                     for k, v in equipment.items()}
    weapons = {}
    for key, row in _entries(role.get('lordWeapon')).items():
        if key != '1':
            continue
        row = _mapping(row)
        weapons[key] = {'level': _number(row.get('level'), 1), 'passiveSkill': {
            k: _number(_mapping(v).get('level'), 1)
            for k, v in _entries(row.get('passiveSkill')).items()}}
    team = {}
    for key, row in _entries(role.get('battleTeam')).items():
        if key not in {'0', '1', '2', '3', '4'}:
            raise GrowthStateError('上阵槽位状态无效，请刷新后重试')
        team[key] = _number(row.get('heroId') if type(row) is dict else row)
    active = [hero for hero in team.values() if hero]
    if len(active) != len(set(active)):
        raise GrowthStateError('上阵武将重复，请刷新阵容后重试')
    return {'roleId': _id(role.get('roleId')), 'serverId': _id(role.get('serverId')),
            'gold': _number(role.get('gold'), -(2 ** 53 - 1)), 'diamond': _number(role.get('diamond')),
            'items': items, 'lord': {'level': _number(lord.get('level'), 1),
                                    'order': _number(lord.get('order'))},
            'heroes': heroes, 'lordWeapon': weapons,
            'lordWeaponId': _number(role.get('lordWeaponId')), 'battleTeam': team}


def _config(config):
    if (type(config) is not dict or config.get('provider') != 'dream'
            or config.get('version') != '22703'):
        raise GrowthStateError('当前端的养成配置尚未核实，已停止')
    return config


def _qty(state, item):
    return state['items'].get(str(item), 0)


def _cost(table, level):
    try:
        return _number(table[level])
    except (IndexError, TypeError):
        raise GrowthStateError('当前等级的消耗配置缺失，已停止') from None


def _step(command, params, label, *, gold=0, items=None, updates=None, **metadata):
    validate_growth_command(command, params)
    return {'command': command, 'params': params, 'label': label,
            'cost': {'gold': gold, 'items': items or {}},
            'updates': updates or [], **metadata}


def _update(*path, value):
    return {'path': list(path), 'value': value}


def _open_pack(pack, number=1, index=0, *, reward=None):
    return _step('item_openpack', {'itemId': pack, 'number': number, 'index': index},
                 '使用库存资源袋' if pack in (3001, 3008, 3009) else '补足本次所需武将碎片',
                 items={str(pack): number}, packReward=reward)


def _funded(step, state, config, reasons):
    """Use funds first; batch material bags and max-lord coin bags."""
    missing = []
    if state['gold'] < step['cost']['gold']:
        missing.append(('金币不足', 3001))
    for item, amount in step['cost']['items'].items():
        if _qty(state, item) < amount:
            missing.append(('进阶石不足' if item == '1003' else '精铁或玩具材料不足',
                            {'1003': 3009, '1006': 3008}.get(item)))
    if not missing:
        return step
    for reason, pack in missing:
        reasons.append(reason)
        if pack is not None and _qty(state, pack):
            # Coin rewards scale with lord level. Before its cap keep those
            # bags for later; at cap avoid a request/read pair for every bag.
            batch = 10 if pack != 3001 or state['lord']['level'] >= config['lordMax'] else 1
            return _open_pack(pack, min(batch, _qty(state, pack)))
    return None


def _fragments(state, config, hero, need, reasons):
    conf = config['heroes'][str(hero)]
    fragment, pack = conf['fragmentId'], conf['packId']
    missing = need - _qty(state, fragment)
    if missing <= 0:
        return None
    choice = config['packs'][str(pack)]['choices'][str(fragment)]
    if choice['value'] != 1:
        raise GrowthStateError('定向碎片礼包数量尚未核实，已停止')
    count = min(missing, _qty(state, pack), 999)
    if not count:
        reasons.append('武将碎片及对应库存自选包不足')
        return None
    return _open_pack(pack, count, choice['index'], reward={'itemId': fragment, 'quantity': count})


def _level_step(state, config, hero=None):
    row = state['lord'] if hero is None else state['heroes'][str(hero)]
    orders = config['lordOrders' if hero is None else 'heroOrders']
    order = orders[str(row['order'])]
    cap = min(order['cap'], config['lordMax'],
              config['lordMax'] if hero is None else state['lord']['level'])
    if row['level'] >= cap:
        return None
    table = config['lordCosts' if hero is None else 'heroCosts']
    count, cost = 0, 0
    for level in range(row['level'], min(cap, row['level'] + 50)):
        unit = _cost(table, level)
        if hero is not None:
            unit += _number(config['heroCostPerLevelAdjustment'])
        if cost + unit > state['gold']:
            break
        cost += unit
        count += 1
    if not count:
        count, cost = 1, _cost(table, row['level'])
        if hero is not None:
            cost += _number(config['heroCostPerLevelAdjustment'])
    command = 'hero_lordupgradelevel' if hero is None else 'hero_heroupgradelevel'
    params = {'upgradeNum': count} if hero is None else {'heroId': hero, 'upgradeNum': count}
    target = ('lord', 'level') if hero is None else ('heroes', str(hero), 'level')
    return _step(command, params, '提升主公等级' if hero is None else '提升肉盾武将等级',
                 gold=cost, updates=[_update(*target, value=row['level'] + count)],
                 goldMode='exact')


def _plan(role, config):
    if _number(_mapping(role).get('power')) >= TARGET_POWER:
        return None, ['已达到80亿战力，请手动推过8000关后回来抽功法']
    config, state, reasons = _config(config), _snapshot(role), []
    # Existing fragments are spent before selecting more. Every selection is
    # limited to the next summon/star cost, not an entire hypothetical build.
    for hero in TANKS:
        conf, key = config['heroes'][str(hero)], str(hero)
        row = state['heroes'].get(key)
        need = conf['summon'] if row is None else (
            conf['starCosts'][row['star']] if row['star'] < conf['maxStar'] else None)
        if need is None:
            continue
        if _qty(state, conf['fragmentId']) < need:
            step = _fragments(state, config, hero, need, reasons)
            if step:
                return step, reasons
            continue
        command = 'hero_synthetic' if row is None else 'hero_heroupgradestar'
        params = {'itemId': conf['fragmentId']} if row is None else {'heroId': hero}
        return _step(command, params, '合成肉盾武将' if row is None else '提升肉盾武将星级',
                     items={str(conf['fragmentId']): need},
                     updates=[] if row is None else [_update('heroes', key, 'star', value=row['star'] + 1)],
                     **({'newHero': key} if row is None else {})), reasons
    for slot, hero in enumerate(TANKS):
        if str(hero) in state['heroes'] and state['battleTeam'].get(str(slot)) != hero:
            if hero in state['battleTeam'].values():
                # Native displacement/swapping has not been verified. Do not
                # manufacture a second slot or guess what happens to its owner.
                raise GrowthStateError('肉盾武将已在其他槽位，请手动调整阵容后重试')
            return _step('hero_gointobattle', {'slot': slot, 'heroId': hero}, '上阵肉盾武将',
                         updates=[_update('battleTeam', str(slot), value=hero)]), reasons

    lord, weapon = state['lord'], config['weapon']
    step = _level_step(state, config)
    if step:
        funded = _funded(step, state, config, reasons)
        if funded:
            return funded, reasons
    order = config['lordOrders'][str(lord['order'])]
    toy = state['lordWeapon'].get('1')
    if lord['level'] >= order['cap'] and str(lord['order'] + 1) in config['lordOrders']:
        conditions = order['conditions']
        ready = all(c['type'] == 10 and toy is not None
                    and weapon['activeStars'][str(toy['level'])] >= c['value'] for c in conditions)
        if ready and order['cost'] >= 0:
            step = _step('hero_lordupgradeorder', {}, '主公进阶',
                         items={str(config['orderItemId']): order['cost']},
                         updates=[_update('lord', 'order', value=lord['order'] + 1)])
            if (funded := _funded(step, state, config, reasons)):
                return funded, reasons
        else:
            reasons.append('主公进阶需要先提升玩具星级')

    if lord['level'] >= weapon['unlockLevel']:
        if state['lordWeaponId'] not in (0, 1):
            reasons.append('已有其他玩具，请手动确认玩具选择')
        elif toy is None:
            cost = weapon['unlockCost']
            step = _step('lordweapon_unlock', {'weaponId': 1}, '解锁库存材料对应玩具',
                         items={str(cost['itemId']): cost['value']}, newWeapon='1')
            if (funded := _funded(step, state, config, reasons)):
                return funded, reasons
        elif state['lordWeaponId'] == 0:
            return _step('lordweapon_changedefaultweapon', {'weaponId': 1}, '装备玩具',
                         updates=[_update('lordWeaponId', value=1)]), reasons
        elif toy['level'] < weapon['maxLevel']:
            costs = weapon['activeCosts'][str(toy['level'])]
            if any(c['type'] != 3 for c in costs):
                raise GrowthStateError('玩具消耗类型尚未核实，已停止')
            items = {}
            for c in costs:
                key = str(c['itemId'])
                items[key] = items.get(key, 0) + _number(c['value'])
            step = _step('lordweapon_upgradeactiveskilllevel', {'weaponId': 1}, '提升玩具主动技能',
                         items=items, updates=[_update('lordWeapon', '1', 'level', value=toy['level'] + 1)])
            if (funded := _funded(step, state, config, reasons)):
                return funded, reasons

    for hero in TANKS:
        key = str(hero)
        if key not in state['heroes']:
            continue
        row = state['heroes'][key]
        if (step := _level_step(state, config, hero)):
            if (funded := _funded(step, state, config, reasons)):
                return funded, reasons
        order = config['heroOrders'][str(row['order'])]
        if (row['level'] >= order['cap'] and row['level'] < lord['level']
                and str(row['order'] + 1) in config['heroOrders'] and order['cost'] >= 0):
            step = _step('hero_heroupgradeorder', {'heroId': hero}, '肉盾武将进阶',
                         items={str(config['heroOrderItemId']): order['cost']},
                         updates=[_update('heroes', key, 'order', value=row['order'] + 1)])
            if (funded := _funded(step, state, config, reasons)):
                return funded, reasons

    if toy is not None and state['lordWeaponId'] == 1:
        stars = sum(state['heroes'][str(hero)]['star'] for hero in state['battleTeam'].values()
                    if str(hero) in state['heroes'])
        for skill, conf in weapon['passives'].items():
            level = toy['passiveSkill'].get(skill)
            if stars < weapon['passiveUnlock'][skill] or level is None:
                reasons.append('玩具被动技能尚未解锁')
                continue
            previous = toy['passiveSkill'].get(str(int(skill) - 1))
            if int(skill) > 1 and (previous is None or previous < weapon['passiveLimit']):
                continue
            if level < conf['passiveMaxLevel']:
                step = _step('lordweapon_upgradepassiveskilllevel', {'weaponId': 1, 'skillId': int(skill)},
                             '提升玩具被动技能', gold=_cost(conf['coinCost'], level),
                             items={str(conf['costItemId']): _cost(conf['costItemNum'], level)},
                             updates=[_update('lordWeapon', '1', 'passiveSkill', skill, value=level + 1)])
                if (funded := _funded(step, state, config, reasons)):
                    return funded, reasons

    cap = min(len(config['equipmentCosts']) - 1, lord['level'])
    for hero in TANKS:
        row = state['heroes'].get(str(hero))
        if row is None:
            continue
        costs = [_cost(config['equipmentCosts'], level) for level in row['equipment'].values() if level < cap]
        if costs:
            step = _step('equipment_batchupgradelevel', {'heroId': hero}, '提升肉盾装备等级',
                         items={'1006': sum(costs)}, equipmentCap=cap)
            if (funded := _funded(step, state, config, reasons)):
                return funded, reasons
    return None, reasons or ['现有资源可支持的养成已完成，尚未达到80亿']


def next_growth_step(role, config):
    """Return one bounded native action, or None; never mutate role/config."""
    try:
        return _plan(role, config)[0]
    except (KeyError, IndexError, TypeError):
        raise GrowthStateError('养成配置或角色字段不完整，已停止') from None


def growth_stop_reason(role, config):
    try:
        step, reasons = _plan(role, config)
        if step is not None:
            return '仍可使用现有资源继续养成'
        return '；'.join(dict.fromkeys(reasons))[:160]
    except (GrowthStateError, KeyError, IndexError, TypeError):
        return '养成状态或配置尚未核实，请刷新后重试'


def _put(value, path, target):
    for key in path[:-1]:
        value = value[key]
    value[path[-1]] = target


def _patch_value(patch, path):
    """Resolve receipt fields, including explicit inventory deletion at zero."""
    value = patch
    for index, key in enumerate(path):
        if value is None and path[0] == 'items':
            return True, 0
        if type(value) is not dict:
            return False, None
        value = _entries(value)
        if key not in value:
            return False, None
        value = value[key]
    return True, value


def _receipt_agrees(receipt, after, changed):
    if type(receipt) is not dict or ('code' in receipt and
            (type(receipt['code']) is not int or receipt['code'] != 0)):
        return False
    patches = [p for k in ('role', 'roleInfo') if type(p := receipt.get(k)) is dict]
    if not patches:
        return False
    for patch in patches:
        for key in ('roleId', 'serverId'):
            if key in patch and _id(patch[key]) != after[key]:
                return False
    for path in changed:
        expected = after
        for key in path:
            expected = expected[key]
        if path[0] == 'items':
            wire_path = path + ['quantity']
        elif path[0] == 'heroes' and path[-2:-1] == ['equipment']:
            wire_path = path + ['level']
        elif path[:1] == ['lordWeapon'] and 'passiveSkill' in path:
            wire_path = path + ['level']
        elif path[0] == 'battleTeam':
            wire_path = path + ['heroId']
        else:
            wire_path = path
        values = [_patch_value(p, wire_path) for p in patches]
        present = [v for found, v in values if found]
        if not present or any(type(v) is not type(expected) or v != expected for v in present):
            return False
    return True


def verify_growth_step(step, before, after, receipt, config):
    """Confirm the planned state change, inventory transfer and native patch."""
    if type(step) is not dict or step != next_growth_step(before, config):
        return False
    a, b = _snapshot(before), _snapshot(after)
    _number(after.get('power'))
    if any(a[k] != b[k] for k in ('roleId', 'serverId', 'diamond')):
        return False
    expected, changed = deepcopy(a), []
    for update in step['updates']:
        _put(expected, update['path'], update['value'])
        changed.append(update['path'])
    if step['command'] == 'hero_gointobattle':
        # Native placement can retain the displaced starter in one previously
        # empty slot. Bind that single move to the original occupant; no other
        # lineup or resource changes are accepted.
        slot = str(step['params']['slot'])
        displaced = a['battleTeam'].get(slot, 0)
        extra = set(b['battleTeam']) - set(expected['battleTeam'])
        if extra:
            if len(extra) != 1 or not displaced:
                return False
            moved = next(iter(extra))
            if b['battleTeam'][moved] != displaced:
                return False
            expected['battleTeam'][moved] = displaced
            changed.append(['battleTeam', moved])
    for field, table in (('newHero', 'heroes'), ('newWeapon', 'lordWeapon')):
        if field in step:
            key = step[field]
            if key in a[table] or key not in b[table]:
                return False
            expected[table][key] = b[table][key]
            changed.append([table, key, 'level'])

    gold_cost = step['cost']['gold']
    expected['gold'] -= gold_cost
    if gold_cost:
        changed.append(['gold'])
    for item, count in step['cost']['items'].items():
        expected['items'][item] = _qty(a, item) - count
        if expected['items'][item] < 0:
            return False
        changed.append(['items', item])

    if step['command'] == 'item_openpack':
        pack = step['params']['itemId']
        contract = config['packs'][str(pack)]
        rewards = receipt.get('reward') if type(receipt) is dict else None
        if type(rewards) is not list or not rewards:
            return False
        gain = 0
        for reward in rewards:
            reward = _mapping(reward)
            amount = _number(reward.get('value'), 1)
            if contract['kind'] == 'gold':
                if type(reward.get('type')) is not int or reward['type'] != 1:
                    return False
            else:
                item = (step['packReward']['itemId'] if contract['kind'] == 'fragment'
                        else contract['itemId'])
                if (type(reward.get('type')) is not int or reward['type'] != 3
                        or type(reward.get('itemId')) is not int or reward['itemId'] != item):
                    return False
            gain += amount
        if contract['kind'] == 'gold':
            expected['gold'] += gain
            changed.append(['gold'])
        else:
            if contract['kind'] == 'item':
                # Native batches may combine identical rewards into one row.
                # Check the total against exactly N configured random bags.
                possible = {0}
                for _ in range(step['params']['number']):
                    possible = {v + unit for v in possible for unit in contract['values']}
                if gain not in possible:
                    return False
            if contract['kind'] == 'fragment' and gain != step['packReward']['quantity']:
                return False
            expected['items'][str(item)] = _qty(a, item) + gain
            changed.append(['items', str(item)])

    if step['command'] == 'equipment_batchupgradelevel':
        hero = str(step['params']['heroId'])
        old, new = a['heroes'][hero]['equipment'], b['heroes'][hero]['equipment']
        cost = 0
        for part, level in old.items():
            if not level <= new[part] <= step['equipmentCap']:
                return False
            cost += sum(_cost(config['equipmentCosts'], n) for n in range(level, new[part]))
            if new[part] != level:
                changed.append(['heroes', hero, 'equipment', part])
        if cost <= 0 or cost > _qty(a, 1006):
            return False
        expected['items']['1006'] = _qty(a, 1006) - cost
        expected['heroes'][hero]['equipment'] = new

    # Native full maps can omit zero-quantity entries. No positive asset may
    # silently disappear or appear, including assets unrelated to this step.
    expected['items'] = {k: v for k, v in expected['items'].items() if v}
    b['items'] = {k: v for k, v in b['items'].items() if v}
    receipt_state = deepcopy(b)
    for path in changed:
        if path[0] == 'items':
            receipt_state['items'].setdefault(path[1], 0)
    return expected == b and _receipt_agrees(receipt, receipt_state, changed)
