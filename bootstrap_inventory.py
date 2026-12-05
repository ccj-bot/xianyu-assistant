"""Reusable owned pet/fish growth; caller owns account identity and writes."""
import re
import asyncio
import logging
TANKS=(111,113,115,117,204)
FISH_CHOICES={111:(8,12095),113:(6,12075),115:(14,12155)}
ORANGE_FISH_CHOICES={117:(14101,14105),204:(14121,14125)}
def quantity(role,item):return role['items'].get(str(item),{}).get('quantity',0)
def emit(value):logging.getLogger(__name__).debug('%s',value)

def integer(value, name, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('Missing or invalid ' + name)
    return value

def same_currency(before, after):
    return all(after.get(k) == before.get(k) for k in ('gold', 'diamond'))

def pet_rows(role):
    """Map the instance UID to its current native slot and raw state."""
    data = role.get('petData')
    if type(data) is not dict or type(data.get('pets')) is not dict:
        raise ValueError('Missing native petData.pets')
    result, slots = {}, set()
    for key, row in data['pets'].items():
        slot = int(key)
        if str(slot) != str(key) or slot in slots or not -1 <= slot <= 256:
            raise ValueError('Invalid/duplicate pet slot')
        slots.add(slot)
        if (slot == -1 and row.get('petId') == 0 and row.get('uId') == ''):
            continue
        uid = row.get('uId')
        if (type(uid) is not str or re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', uid) is None
                or uid in result or type(row.get('petId')) is not int):
            raise ValueError('Invalid/duplicate pet UID')
        result[uid] = (slot, row)
    return result

def selected_pet(role):
    pets = [(uid, slot, row) for uid, (slot, row) in pet_rows(role).items() if row['petId'] == 701]
    if len(pets) > 1:
        raise ValueError('Multiple golden octopuses require an explicit instance selection')
    return pets[0] if pets else None

async def open_pet(run, role, base):
    if selected_pet(role) is not None:
        return role
    old = quantity(role, 37022)
    if old < 1:
        raise ValueError('No gold pet selection pack')
    old_pets = pet_rows(role)
    unlocked = integer(role['petData'].get('unlockedSlot'), 'unlocked pet slots', minimum=1)
    if not any(slot not in {value[0] for value in old_pets.values()} for slot in range(1, unlocked + 1)):
        raise ValueError('Pet board full')
    reward = base['PackConf']['218']['diamondPackRewardWeight'][0]
    if (reward['type'], reward['itemId'], reward['value']) != (58, 701, 1):
        raise ValueError('Gold pet choice drifted')

    def verify(after):
        pets = pet_rows(after)
        added = set(pets) - set(old_pets)
        return (len(added) == 1 and set(old_pets) <= set(pets)
                and pets[next(iter(added))][1]['petId'] == 701
                and pets[next(iter(added))][0] >= 1
                and quantity(after, 37022) == old - 1 and same_currency(role, after))

    role = await run.write('item_openpack', {'itemId': 37022, 'number': 1, 'index': 0}, role,
                           verify, predicted_cost={'itemId': 37022, 'quantity': 1, 'petId': 701})
    emit({'phase': 'pet_open', 'petId': 701, 'slot': selected_pet(role)[1]})
    return role

async def equip_pet(run, role):
    pet = selected_pet(role)
    if pet is None:
        raise ValueError('Open the selected gold pet before equipping')
    uid, slot, _ = pet
    if slot == -1:
        return role
    old_uids = set(pet_rows(role))
    return await run.write('pet_load', {'slotUId': {'slot': slot, 'uId': uid}}, role,
        lambda r: set(pet_rows(r)) == old_uids and selected_pet(r)[0] == uid
                  and selected_pet(r)[1] == -1 and same_currency(role, r))

async def grow_pet(run, role, base, *, target=300):
    maximum = base['PetConf']['701']['petLevelMax']
    if not 1 <= target <= maximum:
        raise ValueError('Target exceeds audited gold pet base cap')
    role = await open_pet(run, role, base)
    role = await equip_pet(run, role)
    while (pet := selected_pet(role))[2]['level'] < target:
        uid, slot, state = pet
        level = integer(state.get('level'), 'pet level')
        exp = integer(state.get('exp'), 'pet exp')
        threshold = base['PetLevelConf'][str(level)]['levelUpConsumeExp']
        if not 0 <= exp < threshold:
            raise ValueError('Pet EXP outside the audited native range')
        old = quantity(role, 15001)
        if old < 1:
            emit({'phase': 'pet', 'stop': 'exp_material', 'level': level})
            return role
        cost = min(old, threshold - exp)
        next_level, next_exp = (level + 1, 0) if exp + cost == threshold else (level, exp + cost)
        before = role

        def verify(after):
            current = selected_pet(after)
            return (current is not None and current[0] == uid and current[1] == -1
                    and current[2]['level'] == next_level and current[2]['exp'] == next_exp
                    and set(pet_rows(after)) == set(pet_rows(before))
                    and quantity(after, 15001) == old - cost and same_currency(before, after))

        role = await run.write('pet_useexpitem',
            {'slotUId': {'slot': slot, 'uId': uid}, 'isOneClick': True}, before, verify,
            predicted_cost={'itemId': 15001, 'quantity': cost})
        if next_level % 20 == 0 or next_level == target:
            emit({'phase': 'pet', 'petId': 701, 'level': next_level, 'power': role['power']})
        await asyncio.sleep(.1)
    return role

async def pet_book(run, role, base):
    """Activate the owned 701 entry, then claim its one-time EXP reward."""
    if selected_pet(role) is None:
        raise ValueError('Pet book requires the owned golden octopus')
    data = role['petData']
    if any(type(data.get(key)) is not dict for key in ('books', 'bookReward', 'bookAttr')):
        raise ValueError('Unknown pet book maps')
    conf = base['PetConf']['701']
    if conf['bookAttrs'] != [{'type': 3, 'value': 10000000}]:
        raise ValueError('Pet book HP quote changed')
    state = data['books'].get('701')
    if type(state) is not int or state not in (0, 1):
        raise ValueError('Unknown/locked pet book entry')
    if state == 0:
        before, hp = role, data['bookAttr'].get('3', 0)
        integer(hp, 'pet book HP')
        role = await run.write('pet_activatebook', {'petId': 701}, before,
            lambda r: r['petData']['books'].get('701') == 1
                      and r['petData']['bookAttr'].get('3') == hp + 10000000
                      and quantity(r, 15001) == quantity(before, 15001) and same_currency(before, r))
        emit({'phase': 'pet_book', 'activated': 701, 'hpAdded': 10000000, 'power': role['power']})
    claimed = role['petData']['bookReward'].get('701', 0)
    if type(claimed) is not int or claimed not in (0, 1):
        raise ValueError('Unknown pet book reward marker')
    if claimed == 0:
        if conf['bookReward'] != [{'type': 3, 'itemId': 15001, 'weight': 1, 'value': 5000}]:
            raise ValueError('Pet book reward quote changed')
        before, old = role, quantity(role, 15001)
        role = await run.write('pet_claimbookreward', {'petId': 701}, before,
            lambda r: r['petData']['bookReward'].get('701') == 1
                      and r['petData']['books'].get('701') == 1
                      and quantity(r, 15001) == old + 5000 and same_currency(before, r))
        emit({'phase': 'pet_book', 'rewardClaimed': 701, 'expItemsAdded': 5000})
    return role

def talent_state(role, base):
    pet = selected_pet(role)
    if pet is None or pet[1] != -1:
        raise ValueError('Talent probe requires the equipped golden octopus')
    uid, slot, state = pet
    conf = base['PetTalentConf'][str(integer(state.get('talentId'), 'talentId', minimum=1))]
    star = base['PetStarConf'][str(integer(state.get('starId'), 'pet starId', minimum=1))]
    if conf['petId'] != 701 or star['petId'] != 701 or base['PetConf']['701']['color'] != 7:
        raise ValueError('Talent/star config belongs to another pet')
    for field in ('talentAttack', 'talentHp'):
        integer(state.get(field), field)
    return uid, slot, state, conf, star

def verify_pet_talent_gain(before, after, receipt, base):
    uid, slot, old, conf, _ = talent_state(before, base)
    new_uid, new_slot, new, _, _ = talent_state(after, base)
    if (uid != new_uid or slot != new_slot or not same_currency(before, after)
            or any(new.get(k) != old.get(k) for k in ('level', 'exp', 'starId', 'talentId'))
            or type(receipt) is not dict or type(receipt.get('attr')) is not int
            or receipt['attr'] not in (1, 2) or type(receipt.get('multi')) is not int
            or receipt['multi'] not in base['PetConstant']['multiplier']):
        return None
    cost = conf['Cost']
    batch = 'batchCount' in receipt or 'full' in receipt
    count = receipt.get('batchCount') if batch else 1
    if (type(count) is not int or count < 1
            or count > quantity(before, cost['itemId']) // cost['value']
            or quantity(after, cost['itemId']) != quantity(before, cost['itemId']) - count * cost['value']
            or quantity(after, 15004) != quantity(before, 15004)):
        return None
    if batch:
        if type(receipt.get('full')) is not bool or type(receipt.get('role')) is not dict:
            return None
        patch = selected_pet(receipt['role'])
        if patch is None or patch[0] != uid or quantity(receipt['role'], cost['itemId']) != quantity(after, cost['itemId']):
            return None
        for field, cap in (('talentAttack', conf['maxAttack']), ('talentHp', conf['maxHP'])):
            if not old[field] <= new[field] <= cap or patch[2].get(field) != new[field]:
                return None
        if receipt['full'] != all(new[field] == conf[cap] for field,cap in (('talentAttack','maxAttack'),('talentHp','maxHP'))):
            return None
    else:
        for attr, field, gain, cap in ((1, 'talentAttack', conf['Attack'], conf['maxAttack']),
                                       (2, 'talentHp', conf['HP'], conf['maxHP'])):
            expected = min(cap, old[field] + gain * receipt['multi']) if receipt['attr'] == attr else old[field]
            if new[field] != expected:
                return None
    return {'mode': ('server_full_batch' if receipt['full'] else 'server_partial_batch') if batch else 'single', 'batchCount': count,
            'itemId': cost['itemId'], 'unitQuantity': cost['value'], 'observedQuantity': count * cost['value']}

async def pet_talent_probe(run, role, base):
    """One native cumulative talent action; never reroll pet quench attributes."""
    uid, slot, state, conf, star = talent_state(role, base)
    if conf['stage'] >= star['talentLimit']:
        emit({'phase': 'pet_talent', 'stop': 'pet_star_limit', 'stage': conf['stage']})
        return role
    if state['talentAttack'] > conf['maxAttack'] or state['talentHp'] > conf['maxHP']:
        raise ValueError('Talent attributes exceed the current native stage')
    full = state['talentAttack'] == conf['maxAttack'] and state['talentHp'] == conf['maxHP']
    command = 'pet_upgradetalent' if full else 'pet_quenchtalent'
    cost = conf['orderCost'] if full else conf['Cost']
    expected_item = 15004 if full else 15003
    if cost['type'] != 3 or cost['itemId'] != expected_item or type(cost['value']) is not int or cost['value'] < 1:
        raise ValueError('Talent material quote changed')
    old, before = quantity(role, expected_item), role
    if old < cost['value']:
        emit({'phase': 'pet_talent', 'stop': 'material', 'itemId': expected_item})
        return role
    observed_cost = {'itemId': expected_item, 'unitQuantity': cost['value']}
    if full:
        candidates = [row for row in base['PetTalentConf'].values()
                      if row['petId'] == 701 and row['stage'] == conf['stage'] + 1]
        if len(candidates) != 1:
            raise ValueError('Next talent stage is unknown')
        next_id = candidates[0]['id']

        def verify(after):
            new_uid, new_slot, new, _, _ = talent_state(after, base)
            return (new_uid == uid and new_slot == slot and new['talentId'] == next_id
                    and all(new.get(k) == state.get(k) for k in ('talentAttack', 'talentHp', 'starId', 'level', 'exp'))
                    and quantity(after, 15004) == old - cost['value']
                    and quantity(after, 15003) == quantity(before, 15003) and same_currency(before, after))

        role = await run.write(command, {'slotUId': {'slot': slot, 'uId': uid}}, before, verify,
                               predicted_cost={**observed_cost, 'observedQuantity': cost['value']})
    else:
        def receipt_ok(after, receipt):
            observed = verify_pet_talent_gain(before, after, receipt, base)
            if observed is None:
                return False
            observed_cost.update(observed)
            return True
        role = await run.write(command, {'slotUId': {'slot': slot, 'uId': uid}}, before,
            lambda r: same_currency(before, r), receipt_verify=receipt_ok, predicted_cost=observed_cost)
    current = selected_pet(role)[2]
    emit({'phase': 'pet_talent', 'command': command, 'talentId': current['talentId'],
          'talentAttack': current['talentAttack'], 'talentHp': current['talentHp'],
          'materialSpent': old - quantity(role, expected_item), 'power': role['power']})
    return role

def fish_equipment(role):
    return {str(hero_id): (integer(role['heroes'][str(hero_id)].get('artifactId'), 'artifactId'),
                           integer(role['heroes'][str(hero_id)].get('pearlId'), 'pearlId'))
            for hero_id in TANKS}

def ordinary_fish_count(role, item_id):
    pearls = role.get('pearlMap')
    if type(pearls) is not dict:
        raise ValueError('Missing pearlMap; plain fish identity is unknown')
    count = sum(1 for row in pearls.values()
                if integer(row.get('artifactId'), 'pearl artifactId') == item_id)
    return max(0, quantity(role, item_id) - count)

async def equip_fish(run, role, base, config):
    for hero_id, (index, item_id) in FISH_CHOICES.items():
        equipped = fish_equipment(role)
        if equipped[str(hero_id)] == (item_id, 0):
            continue
        if equipped[str(hero_id)] != (0, 0):
            raise ValueError('Existing fish/pearl replacement requires its own verified transition')
        choice = base['PackConf']['37']['diamondPackRewardWeight'][index]
        conf = config['ArtifactConf'][str(item_id)]
        if (choice['itemId'] != item_id or choice['value'] != 1
                or not any(a['type'] == 7 and a['value'] > 0 for a in conf['attrs'])):
            raise ValueError('Fish selection or ordinary HP attribute drifted')
        if ordinary_fish_count(role, item_id) < 1:
            packs, fish = quantity(role, 3506), quantity(role, item_id)
            if packs < 1:
                raise ValueError('Insufficient five-star fish selection packs')
            before = role
            role = await run.write('item_openpack', {'itemId': 3506, 'number': 1, 'index': index}, before,
                lambda r: quantity(r, 3506) == packs - 1 and quantity(r, item_id) == fish + 1
                          and ordinary_fish_count(r, item_id) >= 1
                          and fish_equipment(r) == equipped and same_currency(before, r),
                predicted_cost={'itemId': 3506, 'quantity': 1, 'selectedFishId': item_id})
        fish, before = quantity(role, item_id), role
        role = await run.write('artifact_load',
            {'heroId': hero_id, 'itemId': item_id, 'targetHeroId': -1, 'pearlId': 0}, before,
            lambda r: fish_equipment(r)[str(hero_id)] == (item_id, 0)
                      and all(fish_equipment(r)[str(h)] == equipped[str(h)] for h in TANKS if h != hero_id)
                      and quantity(r, item_id) == fish - 1 and same_currency(before, r),
            predicted_cost={'backpackFishId': item_id, 'quantity': 1})
        emit({'phase': 'fish', 'heroId': hero_id, 'itemId': item_id,
              'ordinaryHpPercent': next(a['value'] for a in conf['attrs'] if a['type'] == 7),
              'matchedHeroHpPercent': sum(a['value'] for a in conf.get('attrsLimit', [])
                                         if a['type'] == 7 and conf.get('attrsLimitHero') == hero_id),
              'power': role['power']})
    return role

async def orange_fish(run, role, config):
    """Use fixed duplicate fish costs to fill the remaining two empty slots."""
    table = config['ArtifactConf']
    for hero_id, (base_id, target_id) in ORANGE_FISH_CHOICES.items():
        equipped = fish_equipment(role)
        if equipped[str(hero_id)] == (target_id, 0):
            continue
        if equipped[str(hero_id)] != (0, 0):
            raise ValueError('Orange fish phase only fills an empty hero slot')
        chain, item_id = [base_id], base_id
        while item_id != target_id:
            item_id = integer(table[str(item_id)].get('starUpToItem'), 'next fish ID', minimum=1)
            if item_id in chain or len(chain) >= 5:
                raise ValueError('Orange fish chain drifted')
            chain.append(item_id)
        available = [item for item in chain if ordinary_fish_count(role, item) > 0]
        if not available:
            raise ValueError('No ordinary owned fish in the selected chain')
        item_id = max(available, key=chain.index)
        while item_id != target_id:
            conf = table[str(item_id)]
            material, count, next_id = conf['starItem'], conf['starItemNum'], conf['starUpToItem']
            if material != base_id or count != 2:
                raise ValueError('Orange fish duplicate quote drifted')
            changes = {}
            for key, delta in ((item_id, -int(item_id != material)), (material, -count), (next_id, 1)):
                changes[key] = changes.get(key, 0) + delta
            previous = {key: quantity(role, key) for key in changes}
            if (ordinary_fish_count(role, item_id) < 1
                    or ordinary_fish_count(role, material) < count):
                raise ValueError('Insufficient ordinary fish/duplicates')
            before = role
            role = await run.write('artifact_upgradestar', {'heroId': -1, 'itemId': item_id}, before,
                lambda r: all(quantity(r, key) == previous[key] + delta for key, delta in changes.items())
                          and ordinary_fish_count(r, next_id) >= 1
                          and fish_equipment(r) == equipped and same_currency(before, r),
                predicted_cost={'sourceFishId': item_id, 'materialItemId': material,
                                'materialQuantity': count, 'nextFishId': next_id})
            item_id = next_id
        old, before = quantity(role, target_id), role
        role = await run.write('artifact_load',
            {'heroId': hero_id, 'itemId': target_id, 'targetHeroId': -1, 'pearlId': 0}, before,
            lambda r: fish_equipment(r)[str(hero_id)] == (target_id, 0)
                      and quantity(r, target_id) == old - 1
                      and all(fish_equipment(r)[str(h)] == equipped[str(h)] for h in TANKS if h != hero_id)
                      and same_currency(before, r), predicted_cost={'backpackFishId': target_id, 'quantity': 1})
        emit({'phase': 'fish_orange', 'heroId': hero_id, 'itemId': target_id,
              'hpPercent': sum(a['value'] for a in table[str(target_id)]['attrs'] if a['type'] == 7),
              'power': role['power']})
    return role

def trump_state(role, hero_id):
    hero = role['heroes'][str(hero_id)]
    fields = ('curTrump', 'trumpId', 'trumpId2', 'transTrumpId', 'transTrumpId2')
    state = {field: integer(hero.get(field), field) for field in fields}
    if any(state[key] != 0 for key in fields if key != 'trumpId'):
        raise ValueError('Trump probe requires the first side and no pending conversion')
    return state

async def trump_probe(run, role, config, *, hero_id=111):
    """One native initialization or one locked HP-type level; no rerolls."""
    hero, state = role['heroes'][str(hero_id)], trump_state(role, hero_id)
    if hero['level'] < config['ConstantConf']['trumpUnlock']:
        raise ValueError('Trump requires hero level 701')
    old_id = state['trumpId']
    old_gold, old_diamond, old_stone = role['gold'], role['diamond'], quantity(role, 1016)
    before = role
    others = {h: trump_state(role, h) for h in TANKS if h != hero_id}
    if old_id == 0:
        # The native unlock click uses upgrade(false,false), without a cost
        # preview or a zero-level row. This one-shot probe records actual deltas
        # and only confirms within one first-level quote; it never loops.
        first = config['TrumpCostConf']['1']
        if old_gold < first['upCoinCost'] or old_stone < first['upItemCost']:
            raise ValueError('Crystal initialization materials insufficient')
        observed = {'mode': 'native_initialization_probe', 'quoteAvailable': False,
                    'goldConfirmationCeiling': first['upCoinCost'],
                    'stoneConfirmationCeiling': first['upItemCost']}

        def verify(after):
            new = trump_state(after, hero_id)
            conf = config['TrumpConf'].get(str(new['trumpId']))
            valid = (conf is not None and conf['trumpLevel'] == 1
                     and 0 <= old_gold - after['gold'] <= first['upCoinCost']
                     and 0 <= old_stone - quantity(after, 1016) <= first['upItemCost']
                     and after['diamond'] == old_diamond
                     and all(trump_state(after, h) == old for h, old in others.items()))
            if valid:
                observed.update(observedGoldSpent=old_gold-after['gold'],
                                observedStoneSpent=old_stone-quantity(after, 1016))
            return valid
        role = await run.write('trump_upgrade', {'heroId': hero_id, 'isLocked': False, 'isTrans': False},
                               before, verify, predicted_cost=observed)
    else:
        conf = config['TrumpConf'][str(old_id)]
        maximum = max((r for r in config['TrumpConf'].values() if r['trumpType'] == conf['trumpType']),
                      key=lambda r: r['trumpLevel'])
        if not any(a['type'] in (3, 7) and a['value'] > 0 for a in maximum['trumpAttr']):
            emit({'phase': 'trump_probe', 'stop': 'non_hp_type', 'heroId': hero_id,
                  'trumpId': old_id, 'type': conf['trumpType'], 'level': conf['trumpLevel']})
            return role
        if conf['trumpLevel'] >= maximum['trumpLevel']:
            return role
        cost = config['TrumpCostConf'][str(conf['trumpLevel'])]
        if old_gold < cost['upCoinCost'] or old_stone < cost['upItemCost'] or old_diamond < cost['lockCost']:
            raise ValueError('Locked trump upgrade materials insufficient')
        role = await run.write('trump_upgrade', {'heroId': hero_id, 'isLocked': True, 'isTrans': False}, before,
            lambda r: trump_state(r, hero_id)['trumpId'] == old_id + 1
                      and r['gold'] == old_gold - cost['upCoinCost']
                      and r['diamond'] == old_diamond - cost['lockCost']
                      and quantity(r, 1016) == old_stone - cost['upItemCost']
                      and all(trump_state(r, h) == old for h, old in others.items()),
            predicted_cost={'gold': cost['upCoinCost'], 'diamond': cost['lockCost'],
                            'itemId': 1016, 'quantity': cost['upItemCost']})
    current = config['TrumpConf'][str(trump_state(role, hero_id)['trumpId'])]
    emit({'phase': 'trump_probe', 'heroId': hero_id, 'trumpId': current['id'],
          'type': current['trumpType'], 'level': current['trumpLevel'], 'attrs': current['trumpAttr'],
          'goldSpent': old_gold-role['gold'], 'diamondSpent': old_diamond-role['diamond'],
          'stoneSpent': old_stone-quantity(role, 1016), 'power': role['power']})
    return role

async def grow_trump(run, role, config, *, hero_id=111, target=60):
    """Reuse the verified one-step contract; keep an existing HP type only."""
    if type(target) is not int or not 1 <= target <= 60:
        raise ValueError('Trump target must be 1..60')
    while True:
        old_id = trump_state(role, hero_id)['trumpId']
        if old_id and config['TrumpConf'][str(old_id)]['trumpLevel'] >= target:
            return role
        role = await trump_probe(run, role, config, hero_id=hero_id)
        if trump_state(role, hero_id)['trumpId'] == old_id:
            return role
        await asyncio.sleep(.1)
