"""Native club technology and holy-beast transitions used by Dream automation."""
import asyncio,math
from bootstrap_inventory import quantity,integer,same_currency,emit
HB_HEROES=(111,113)

def hb_state(role, hero_id):
    state = role['heroes'][str(hero_id)].get('hB')
    if type(state) is not dict or type(state.get('active')) is not bool:
        raise ValueError('Missing authoritative hB state')
    integer(state.get('order'), 'hB order')
    for key in ('attack', 'hp', 'speed'):
        value = state.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError('Invalid hB attribute')
    return state


async def unlock_hb(run, role, heroes=HB_HEROES):
    for hero_id in heroes:
        before_hb = dict(hb_state(role, hero_id))
        if before_hb['active']:
            continue
        old = quantity(role, 10001)
        if old < 1:
            emit({'phase': 'hb_unlock', 'stop': 'orb_insufficient', 'heroId': hero_id})
            return role
        before = role
        role = await run.write('hb_unlock', {'heroId': hero_id}, before,
            lambda r: hb_state(r, hero_id)['active'] is True
                      and hb_state(r, hero_id)['order'] == before_hb['order']
                      and quantity(r, 10001) == old - 1
                      and same_currency(before, r),
            predicted_cost={'itemId': 10001, 'quantity': 1})
        emit({'phase': 'hb_unlock', 'heroId': hero_id,
              'order': hb_state(role, hero_id)['order'], 'power': role['power']})
    return role


def hb_full(state, orders):
    cap = orders[str(state['order'])]
    return all(round(state[key], 7) >= round(cap[field], 7)
               for key, field in (('attack', 'maxAttack'), ('hp', 'maxHP'), ('speed', 'maxSpeed')))


def verify_hb_quench_transition(before, after, receipt, hero_id, base):
    """Return observed cost only for a verified single roll or full server batch.

    The native request has no count parameter. The server can return a full
    batch: attr/multi describe its final roll, not the entire state delta.
    Partial batches require an explicit false flag and a matching state patch.
    """
    if (type(receipt) is not dict or type(receipt.get('attr')) is not int
            or receipt['attr'] not in (1, 2, 3) or type(receipt.get('multi')) is not int
            or receipt['multi'] not in base['HolyBeastConstant']['multiplier']):
        return None
    constants, orders = base['HolyBeastConstant'], base['HolyBeastOrderConf']
    cost = constants['upgradeCost']
    previous, current = hb_state(before, hero_id), hb_state(after, hero_id)
    if (current['order'] != previous['order'] or not current['active']
            or not same_currency(before, after)):
        return None
    fields = ('attack', 'hp', 'speed')
    caps = ('maxAttack', 'maxHP', 'maxSpeed')
    batch = 'batchCount' in receipt or 'full' in receipt
    count = receipt.get('batchCount') if batch else 1
    if type(count) is not int or count < 1 or count > quantity(before, cost['itemId']) // cost['value']:
        return None
    if quantity(after, cost['itemId']) != quantity(before, cost['itemId']) - count * cost['value']:
        return None
    if batch:
        if type(receipt.get('full')) is not bool:
            return None
        patch = receipt.get('role')
        if (type(patch) is not dict or not previous['active']
                or quantity(patch, cost['itemId']) != quantity(after, cost['itemId'])):
            return None
        patch_hb = hb_state(patch, hero_id)
        if patch_hb['order'] != current['order'] or patch_hb['active'] is not True:
            return None
        filled = []
        for key, cap_key in zip(fields, caps):
            cap = orders[str(previous['order'])][cap_key]
            if (current[key] < previous[key]
                    or current[key] > cap + 1e-6
                    or not math.isclose(patch_hb[key], current[key], rel_tol=0, abs_tol=1e-6)):
                return None
            filled.append(math.isclose(current[key], cap, rel_tol=0, abs_tol=1e-6))
        if receipt['full'] != all(filled):
            return None
    else:
        increments = ('attackUp', 'hpUp', 'speedUp')
        for index, key in enumerate(fields, 1):
            expected = previous[key]
            if index == receipt['attr']:
                expected = min(orders[str(previous['order'])][caps[index-1]],
                               expected + constants[increments[index-1]] * receipt['multi'])
            if not math.isclose(current[key], expected, rel_tol=0, abs_tol=1e-6):
                return None
    mode = ('server_full_batch' if receipt['full'] else 'server_partial_batch') if batch else 'single'
    return {'mode': mode, 'batchCount': count,
            'itemId': cost['itemId'], 'unitQuantity': cost['value'], 'observedQuantity': count * cost['value']}


async def grow_hb(run, role, base, *, target_order=1, max_quenches=500, heroes=HB_HEROES):
    """Reach successive milestones for both heroes; a zero multiplier is valid."""
    if not 1 <= target_order <= 50 or not 1 <= max_quenches <= 10000:
        raise ValueError('Invalid hB milestone/budget')
    role = await unlock_hb(run, role, heroes)
    orders, constants = base['HolyBeastOrderConf'], base['HolyBeastConstant']
    used = 0
    for milestone in range(1, target_order + 1):
        for hero_id in heroes:
            while (state := hb_state(role, hero_id))['order'] < milestone:
                if not state['active']:
                    return role
                before, previous = role, dict(state)
                if hb_full(state, orders):
                    cost = orders[str(state['order'])]['orderCost']
                    old = quantity(role, cost['itemId'])
                    if old < cost['value']:
                        emit({'phase': 'hb', 'stop': 'order_material', 'heroId': hero_id})
                        return role
                    def verified_order(after,receipt):
                        multi=receipt.get('multi')
                        patch=receipt.get('role',receipt.get('roleInfo',{}))
                        return (type(multi) is int and 0<=multi<=10
                                  and hb_state(after,hero_id)['order']==previous['order']+multi
                                  and all(hb_state(after,hero_id).get(k)==v
                                          for k,v in hb_state(patch,hero_id).items())
                                  and quantity(after,cost['itemId'])==old-(cost['value'] if multi else 0))
                    role = await run.write('hb_upgradeorder', {'heroId': hero_id}, before,
                        lambda r: hb_state(r, hero_id)['active'] is True
                                  and all(math.isclose(hb_state(r, hero_id)[k], previous[k], abs_tol=1e-6)
                                          for k in ('attack', 'hp', 'speed'))
                                  and same_currency(before, r),receipt_verify=verified_order, predicted_cost=cost)
                    emit({'phase': 'hb_order', 'heroId': hero_id,
                          'order': hb_state(role, hero_id)['order'], 'power': role['power']})
                    if hb_state(role,hero_id)['order']==previous['order']:
                        emit({'phase':'hb','stop':'native_no_advance','heroId':hero_id})
                        return role
                    continue
                if used >= max_quenches:
                    emit({'phase': 'hb', 'stop': 'quench_budget', 'used': used})
                    return role
                cost = constants['upgradeCost']
                old = quantity(role, cost['itemId'])
                if old < cost['value']:
                    emit({'phase': 'hb', 'stop': 'quench_material', 'used': used})
                    return role

                observed_cost = {'itemId': cost['itemId'], 'unitQuantity': cost['value'],
                                 'actualCostSource': 'receipt_count_and_fresh_inventory'}

                def receipt_ok(after, receipt):
                    observed = verify_hb_quench_transition(before, after, receipt, hero_id, base)
                    if observed is None:
                        return False
                    observed_cost.update(observed)
                    return True

                role = await run.write('hb_quench', {'heroId': hero_id}, before,
                    lambda r: hb_state(r, hero_id)['order'] == previous['order']
                              and hb_state(r, hero_id)['active'] is True
                              and same_currency(before, r),
                    receipt_verify=receipt_ok, predicted_cost=observed_cost)
                used += 1
                if observed_cost['mode'] != 'single' or used % 50 == 0:
                    emit({'phase': 'hb_quench', 'heroId': hero_id, 'used': used,
                          'batchCount': observed_cost['batchCount'],
                          'materialSpent': observed_cost['observedQuantity'],
                          'order': hb_state(role, hero_id)['order'], 'power': role['power']})
                await asyncio.sleep(.1)
    return role



def level(role, tech):
    value = role['legionResearch'].get(str(tech), 0)
    if type(value) is not int or value < 0:
        raise ValueError('Unexpected native technology level')
    return value


async def research(run, role, ap, tech, maximum=False):
    before = role
    old = level(role, tech)
    cap = ap['ResearchConf'][str(tech)]['researchMaxLevel']
    costs = {r['researchLv']: r for r in ap['LegionResearchConf'].values() if r['researchID'] == tech}
    if old >= cap:
        return role
    next_cost = costs[old + 1]
    if role['gold'] < next_cost['researchCoinCost'] or quantity(role, 1014) < next_cost['researchCost']:
        emit({'stop': 'technology_materials', 'tech': tech, 'level': old})
        return role

    def verify(after):
        current = level(after, tech)
        if not old < current <= cap or (not maximum and current != old + 1):
            return False
        gold_cost = sum(costs[n]['researchCoinCost'] for n in range(old + 1, current + 1))
        club_cost = sum(costs[n]['researchCost'] for n in range(old + 1, current + 1))
        return (after['gold'] == before['gold'] - gold_cost
                and quantity(after, 1014) == quantity(before, 1014) - club_cost
                and after['legionId'] == before['legionId'])

    role = await run.write('legion_research', {'researchId': tech, 'isMax': maximum}, role, verify,
                           predicted_cost={'nextLevelGold': next_cost['researchCoinCost'],
                                           'nextLevelClubCoin': next_cost['researchCost']})
    emit({'phase': 'technology', 'tech': tech, 'level': level(role, tech), 'power': role['power']})
    return role
