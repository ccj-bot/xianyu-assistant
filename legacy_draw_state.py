"""Strict projections and native receipt reconciliation for Legacy draws."""
from copy import deepcopy

from cultivation_state import inventory
from feature_run import FeatureStop


def require(condition, reason='legacy_shape'):
    if not condition:
        raise FeatureStop(reason)


def number(value, minimum=0, maximum=2 ** 53 - 1):
    require(type(value) is int and minimum <= value <= maximum)
    return value


def identity(node, role_id, server_id):
    require(type(node) is dict)
    for key, expected in (('roleId', role_id), ('serverId', server_id)):
        if key in node:
            value = node[key]
            require(type(value) in (str, int) and str(value).isascii()
                    and str(value).isdigit() and str(int(value)) == str(int(expected)), 'role_shape')


def legacy_state(body, role_id, server_id):
    identity(body, role_id, server_id)
    if 'role' in body:
        identity(body['role'], role_id, server_id)
    state = body.get('roleLegacy')
    identity(state, role_id, server_id)
    for key in ('scheduleId', 'exp', 'createLevelId', 'createLevelEndTime'):
        number(state.get(key), 1 if key in ('scheduleId', 'createLevelId') else 0)
    require(state['createLevelId'] <= 10)
    storage = state.get('legacyStorage')
    require(type(storage) is dict and len(storage) <= 10000)
    require(type(state.get('usedUId')) is str)
    for uid, row in storage.items():
        require(type(uid) is str and 1 <= len(uid) <= 128 and type(row) is dict)
        require(row.get('uId') == uid)
        number(row.get('legacyId'), 1)
        number(row.get('scheduleId'), 1)
    return deepcopy({key: state[key] for key in (
        'scheduleId', 'exp', 'createLevelId', 'createLevelEndTime', 'legacyStorage', 'usedUId')})


def active_season(config, legacy, role, now):
    """Fresh service schedule must match the current version's actual calendar."""
    number(now, 10 ** 11)
    rows = [row for row in config['LegacyScheduleConf'].values()
            if row['legacyStart'] * 1000 <= now < row['legacyEnd'] * 1000]
    require(len(rows) == 1 and rows[0]['id'] == legacy['scheduleId'], 'legacy_season')
    return rows[0]


def exchange_privilege(config, season, role):
    counts, times = role.get('statistics'), role.get('statisticsTime')
    if type(counts) is not dict or type(times) is not dict:
        return None
    amount, stamp = counts.get('legacy:charge'), times.get('legacy:charge')
    if type(amount) is not int or amount < 0 or type(stamp) is not int:
        return None
    if not season['legacyStart'] <= stamp < season['legacyEnd']:
        return False
    rows = sorted(config['LegacyChargeReward'].values(), key=lambda row: row['vipSpend'])
    qualified = [row for row in rows if row['vipSpend'] <= amount]
    return bool(qualified and qualified[-1]['exchangeIfUnlock'] == 1)


def materials(body, provider, role_id, server_id):
    role = body.get('role')
    identity(role, role_id, server_id)
    items = inventory(body)
    # A verified full role's item map omits unowned item IDs.
    items.setdefault(37007, 0)
    return {'provider': provider, 'roleId': role_id, 'serverId': server_id,
            'diamond': number(role.get('diamond')), 'items': items}


def quality(config, row):
    conf = config['LegacyConf'].get(str(row['legacyId']))
    require(type(conf) is dict)
    return number(conf.get('color'), 1, 7)


def _rewards(receipt):
    """Only item rewards are established for this resolve workflow."""
    rows = receipt.get('reward')
    require(type(rows) is list and len(rows) <= 100, 'legacy_receipt')
    result = {}
    for row in rows:
        require(type(row) is dict and type(row.get('type')) is int and row['type'] == 3,
                'legacy_receipt')
        item = number(row.get('itemId'), 1)
        result[item] = result.get(item, 0) + number(row.get('value'))
    return result


def merge_legacy_receipt(before, receipt, role_id, server_id):
    patch=receipt.get('roleLegacy');identity(patch,role_id,server_id)
    full={'scheduleId','exp','createLevelId','createLevelEndTime','usedUId','legacyStorage'}
    merged=deepcopy(patch) if full<=set(patch) else deepcopy(before)
    for key in full-{'legacyStorage'}:
        if key in patch:merged[key]=patch[key]
    if 'legacyStorage' in patch and not full<=set(patch):
        require(type(patch['legacyStorage']) is dict,'legacy_receipt')
        for uid,row in patch['legacyStorage'].items():
            if row is None:
                require(uid in merged['legacyStorage'],'legacy_receipt');del merged['legacyStorage'][uid]
            else:
                require(type(row) is dict and row.get('uId')==uid,'legacy_receipt')
                merged['legacyStorage'][uid]=deepcopy(row)
    return legacy_state({'roleLegacy':merged},role_id,server_id)


def project_draw_receipt(config,command,params,before,stock,receipt,role_id,server_id):
    """Use actual native balance patches, never inferred spending, between reads."""
    if command not in ('legacy_create','legacy_resolve') or before['createLevelId']!=10:return None
    role=receipt.get('role',{});items=role.get('items') if isinstance(role,dict) else None
    if not isinstance(items,dict) or '37007' not in items:return None
    identity(role,role_id,server_id)
    after=merge_legacy_receipt(before,receipt,role_id,server_id);after_stock=deepcopy(stock)
    for key,row in items.items():
        item=number(int(key),1)
        require(str(item)==str(key),'legacy_receipt')
        if row is None:after_stock['items'][item]=0
        else:
            require(type(row) is dict and row.get('itemId',item)==item,'legacy_receipt')
            after_stock['items'][item]=number(row.get('quantity'))
    if 'diamond' in role:after_stock['diamond']=number(role['diamond'])
    added=reconcile(config,command,params,before,stock,receipt,after,after_stock,role_id,server_id)
    return after,after_stock,added


def reconcile(config, command, params, before, before_materials, receipt, after,
              after_materials, role_id, server_id):
    """Require exact inventory deltas, UID changes and receipt/read agreement.

    Upgrade experience consumption is not established by the client. Both native
    observed models (retained or threshold deducted) are bounded and explicitly
    reconciled; later planning always uses fresh actual experience.
    """
    identity(receipt, role_id, server_id)
    if 'role' in receipt:
        identity(receipt['role'], role_id, server_id)
    patch = receipt.get('roleLegacy')
    identity(patch, role_id, server_id)
    required = {'legacy_create': 'legacyStorage', 'legacy_resolve': 'legacyStorage',
                'legacy_exchangeexp': 'exp', 'legacy_upgradecreatelevel': 'createLevelEndTime',
                'legacy_speedcreatelevel': 'createLevelId'}
    instant_upgrade = (command == 'legacy_upgradecreatelevel' and
                       patch.get('createLevelId') == before['createLevelId'] + 1)
    require(command in required and (required[command] in patch or instant_upgrade), 'legacy_receipt')
    echoed = merge_legacy_receipt(before,receipt,role_id,server_id)
    require(echoed == after, 'legacy_receipt')
    require(before['scheduleId'] == after['scheduleId'], 'legacy_season')
    old, new = before['legacyStorage'], after['legacyStorage']
    added, removed = set(new) - set(old), set(old) - set(new)
    require(all(old[uid] == new[uid] for uid in set(old) & set(new)), 'legacy_receipt')
    require(before['usedUId'] == after['usedUId'], 'legacy_receipt')
    item_delta, diamond_delta = {}, 0
    level, exp = before['createLevelId'], before['exp']
    expected_exp = {exp}
    expected_level = level
    if command == 'legacy_create':
        count = params['num']
        uids = receipt.get('uIds')
        require(type(uids) is list and len(uids) == count
                and all(type(uid) is str for uid in uids)
                and len(set(uids)) == count and set(uids) == added and not removed, 'legacy_receipt')
        require(all(new[uid]['scheduleId'] == before['scheduleId'] for uid in added), 'legacy_receipt')
        item_delta[37007] = -count * config['LegacyConstant']['createLegacyConsume']['value']
        gain = count * config['LegacyConstant']['createLegacyExp']
        expected_exp = {exp + gain} if level < 10 else {exp, exp + gain}
        require(after['createLevelEndTime'] == before['createLevelEndTime'], 'legacy_receipt')
    elif command == 'legacy_exchangeexp':
        require(not added and not removed, 'legacy_receipt')
        amount = params['itemCnt']
        unit, gain = config['LegacyConstant']['exchangeExpRate']
        item_delta[37007] = -amount
        expected_exp = {exp + amount // unit * gain}
        require(after['createLevelEndTime'] == before['createLevelEndTime'], 'legacy_receipt')
    elif command == 'legacy_resolve':
        require(not added and removed == set(params['uIds']), 'legacy_receipt')
        item_delta = _rewards(receipt)
        gain = sum(config['LegacyConf'][str(old[uid]['legacyId'])]['resolveExp'] for uid in removed)
        expected_exp = {exp + gain} if level < 10 else {exp, exp + gain}
        require(after['createLevelEndTime'] == before['createLevelEndTime'], 'legacy_receipt')
    elif command == 'legacy_upgradecreatelevel':
        require(not added and not removed and level < 10, 'legacy_receipt')
        required = config['LegacyCreateLevelConf'][str(level)]['levelUpConsume']
        require(exp >= required, 'legacy_receipt')
        expected_exp = {exp, exp - required}
        if instant_upgrade:
            expected_level = level + 1
            require(after['createLevelId'] == expected_level and after['createLevelEndTime'] == 0,
                    'legacy_receipt')
        else:
            require(after['createLevelId'] == level and after['createLevelEndTime'] > before['createLevelEndTime'],
                    'legacy_receipt')
    elif command == 'legacy_speedcreatelevel':
        require(not added and not removed and level < 10, 'legacy_receipt')
        diamond_delta = -params['diamond']
        expected_level = level + 1
        require(after['createLevelEndTime'] == 0, 'legacy_receipt')
    else:
        raise FeatureStop('legacy_receipt')
    require(after['exp'] in expected_exp and after['createLevelId'] == expected_level, 'legacy_receipt')
    require(after_materials['diamond'] - before_materials['diamond'] == diamond_delta, 'legacy_receipt')
    for item in set(before_materials['items']) | set(after_materials['items']) | set(item_delta):
        require(after_materials['items'].get(item, 0) - before_materials['items'].get(item, 0)
                == item_delta.get(item, 0), 'legacy_receipt')
    return tuple(sorted(added))
