"""Bounded native battle snapshots and fingerprints without transport."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arena_observation import parse_arena_combat_team, parse_arena_outcome
from game_client import GameError


def team(role_id):
    return {'roleId': role_id, 'power': 100, 'team': {
        '0': {'id': 101, 'index': 0, 'level': 400, 'star': 8, 'order': 2,
              'skin': 0, 'attribute': {'1': 20, '2': 2 ** 60}, 'enchantMap': {}}},
        'weaponId': 0, 'petUId': '', 'petId': 0, 'lordSkinId': 0}


def response():
    return {'battleData': {'leftTeam': team(42), 'rightTeam': team(43),
                           'result': {'isWin': True, 'isTimeout': 0}}}


class ArenaObservationTests(unittest.TestCase):
    def outcome(self, body, provider='cs'):
        return parse_arena_outcome(body, provider=provider, own_role_id='42', target_role_id='43')

    def assert_bad(self, action):
        with self.assertRaises(GameError) as caught:
            action()
        self.assertEqual(caught.exception.kind, 'arena_battle_shape')

    def test_both_supported_providers_bind_teams_and_native_result(self):
        for provider in ('cs', 'wushuang'):
            view = self.outcome(response(), provider)
            self.assertTrue(view['isWin'])
            self.assertFalse(view['timedOut'])
            self.assertEqual(view['left']['roleId'], '42')
            self.assertEqual(view['right']['roster'][0]['id'], '101')
            self.assertEqual(view['left']['roster'][0]['attribute']['2'], str(2 ** 60))
            self.assertEqual(len(view['fingerprint']), 64)

    def test_sparse_optional_fields_stay_none_and_do_not_block_empty_pet_accounts(self):
        body = response()
        body['battleData']['leftTeam'] = {'roleId': 42, 'team': {'0': {'id': 101, 'index': 0}}}
        view = self.outcome(body)
        self.assertIsNone(view['left']['petUId'])
        self.assertIsNone(view['left']['weaponId'])
        self.assertIsNone(view['left']['roster'][0]['level'])
        self.assertIsNone(view['left']['roster'][0]['attribute'])

    def test_wrong_role_and_top_level_outcome_fallback_are_rejected(self):
        for path, value in (('leftTeam', 43), ('rightTeam', 42)):
            body = response()
            body['battleData'][path]['roleId'] = value
            self.assert_bad(lambda: self.outcome(body))
        body = response()
        del body['battleData']['result']
        body['isWin'] = True
        self.assert_bad(lambda: self.outcome(body))
        with self.assertRaises(GameError) as caught:
            self.outcome(response(), 'dream')
        self.assertEqual(caught.exception.kind, 'unsupported')

    def test_native_null_enchantment_and_optional_fields_are_absent(self):
        body = response()
        left = body['battleData']['leftTeam']
        fighter = left['team']['0']
        fighter['enchantMap'] = None
        fighter['skill'] = None
        left['attributeBonus'] = None
        observed = self.outcome(body)
        self.assertIsNone(observed['left']['roster'][0]['enchantMap'])
        read = parse_arena_combat_team({'teamInfo': left}, role_id=42)
        self.assertEqual(read['fingerprint'], observed['leftFingerprint'])
        for row, key in ((fighter, 'enchantMap'), (fighter, 'skill'), (left, 'attributeBonus')):
            del row[key]
        self.assertEqual(self.outcome(body)['leftFingerprint'], observed['leftFingerprint'])

    def test_result_flags_are_strict_and_timeout_is_not_suppressed(self):
        for win in (None, 1, 'true'):
            body = response()
            body['battleData']['result']['isWin'] = win
            self.assert_bad(lambda: self.outcome(body))
        for timeout in (True, '0', 0.0, 2):
            body = response()
            body['battleData']['result']['isTimeout'] = timeout
            self.assert_bad(lambda: self.outcome(body))
        body = response()
        body['battleData']['result']['isTimeout'] = 1
        self.assertTrue(self.outcome(body)['timedOut'])
        del body['battleData']['result']['isTimeout']
        self.assertIsNone(self.outcome(body)['timedOut'])

    def test_sparse_defeat_omits_false_flag_without_inventing_a_win(self):
        body = response()
        del body['battleData']['result']['isWin']
        self.assertFalse(self.outcome(body)['isWin'])

    def test_random_battle_stats_do_not_change_selected_formation(self):
        body = response()
        baseline = self.outcome(body)
        fighter = body['battleData']['rightTeam']['team']['0']
        fighter.update(attribute={'5': 0.13, '7': 0.13}, enchantMap={'59': 17.0},
                       curHp=1, curEnergy=1)
        changed = self.outcome(body)
        self.assertNotEqual(baseline['rightFingerprint'], changed['rightFingerprint'])
        self.assertEqual(baseline['rightFormationFingerprint'], changed['rightFormationFingerprint'])
        fighter['level'] += 1
        self.assertNotEqual(baseline['rightFormationFingerprint'], self.outcome(body)['rightFormationFingerprint'])

    def test_random_outcome_and_private_fields_never_change_fingerprint_or_escape(self):
        body = response()
        before = self.outcome(body)
        body['battleData'].update(randomSeed='PRIVATE_SENTINEL', seed=8, secret='PRIVATE_SENTINEL')
        body['battleData']['result'].update(isWin=False, isTimeout=1, seed=20)
        body['battleData']['leftTeam'].update(name='PRIVATE_SENTINEL', private='PRIVATE_SENTINEL')
        body['battleData']['leftTeam']['team']['0'].update(secret='PRIVATE_SENTINEL')
        original = deepcopy(body)
        after = self.outcome(body)
        self.assertEqual(before['fingerprint'], after['fingerprint'])
        self.assertEqual(body, original)
        self.assertNotIn('PRIVATE_SENTINEL', json.dumps(after))

    def test_roster_equipment_and_attribute_changes_change_fingerprint(self):
        baseline = self.outcome(response())['fingerprint']
        for field, value in (('level', 401), ('star', 9), ('order', 3), ('skin', 1),
                             ('attribute', {'1': 21}), ('enchantMap', {'1': 1}),
                             ('attack', 20), ('defense', 5), ('curHp', 1), ('hp', 100),
                             ('curEnergy', 1), ('speed', 10), ('type', 1), ('color', 1),
                             ('activeSkill', 3), ('skill', [1, 2]),
                             ('redQuenchCnt', 1), ('enchantGroupCnt', 2)):
            body = response()
            body['battleData']['rightTeam']['team']['0'][field] = value
            self.assertNotEqual(self.outcome(body)['fingerprint'], baseline)
        for field, value in (('weaponId', 1), ('petUId', 'pet-1'), ('petId', 1), ('lordSkinId', 1),
                             ('weaponActiveLevelId', 1), ('petEvo', 1), ('petActiveSkillId', 1),
                             ('lordSkill', [1]), ('levelWeaponSkillId', [2]),
                             ('petPassiveSkillIds', [3]), ('tapAttack', 20),
                             ('attributeBonus', {'1': 2})):
            body = response()
            body['battleData']['rightTeam'][field] = value
            self.assertNotEqual(self.outcome(body)['fingerprint'], baseline)

    def test_sponsor_and_accept_when_present_must_match_the_bound_directions(self):
        body = response()
        result = body['battleData']['result']
        result.update(sponsor={'roleId': 42}, accept={'roleId': 43})
        self.assertTrue(self.outcome(body)['isWin'])
        result['sponsor']['roleId'] = 43
        self.assert_bad(lambda: self.outcome(body))
        result['sponsor']['roleId'] = 42
        result['accept']['roleId'] = 42
        self.assert_bad(lambda: self.outcome(body))
        del result['accept']
        self.assert_bad(lambda: self.outcome(body))

    def test_map_order_and_integer_string_keys_are_canonical(self):
        body = response()
        baseline = self.outcome(body)['fingerprint']
        body['battleData']['leftTeam']['team'] = {0: body['battleData']['leftTeam']['team']['0']}
        body['battleData']['leftTeam']['team'][0]['attribute'] = {2: 2 ** 60, 1: 20}
        self.assertEqual(self.outcome(body)['fingerprint'], baseline)
        body['battleData']['leftTeam']['team']['0'] = deepcopy(body['battleData']['leftTeam']['team'][0])
        self.assert_bad(lambda: self.outcome(body))

    def test_native_double_stats_above_safe_integer_range_remain_observed(self):
        body = response()
        fighter = body['battleData']['leftTeam']['team']['0']
        fighter.update(attack=1.5e30, hp=2e31)
        view = self.outcome(body)
        self.assertEqual(view['left']['roster'][0]['attack'], 1.5e30)
        baseline = view['fingerprint']
        fighter['level'] = 400  # IDs remain strict integers.
        fighter['attribute']['1'] = 20.0
        self.assertEqual(self.outcome(body)['fingerprint'], baseline)

    def test_native_unequipped_skin_sentinel_is_preserved(self):
        # CS game index.48a4c.js:154699/154727/154754 use skin=-1.
        body = response()
        body['battleData']['leftTeam']['team']['0'].update(skin=-1, curEnergy=-1)
        view = self.outcome(body)
        self.assertEqual(view['left']['roster'][0]['skin'], -1)
        self.assertEqual(view['left']['roster'][0]['curEnergy'], -1)
        team_view = parse_arena_combat_team({'teamInfo': body['battleData']['leftTeam']}, role_id=42)
        self.assertEqual(team_view['fingerprint'], view['leftFingerprint'])
        for value in (-2, True, 1.0):
            body['battleData']['leftTeam']['team']['0']['skin'] = value
            self.assert_bad(lambda: self.outcome(body))

    def test_present_invalid_fields_missing_identity_and_oversized_maps_fail(self):
        for field, value in (('id', True), ('index', None), ('level', 1.5), ('skin', True),
                             ('attack', float('inf')), ('hp', True), ('curEnergy', '0'),
                             ('skill', [True]), ('skill', [1] * 513), ('activeSkill', []),
                             ('attribute', []), ('attribute', {'1': float('nan')}),
                             ('enchantMap', {'1': False}), ('attribute', {str(i): 1 for i in range(513)})):
            body = response()
            body['battleData']['leftTeam']['team']['0'][field] = value
            self.assert_bad(lambda: self.outcome(body))
        for field, value in (('weaponActiveLevelId', True), ('lordSkill', ['1']),
                             ('petPassiveSkillIds', [1] * 513), ('petEvo', -1),
                             ('tapAttack', float('nan')), ('attributeBonus', [])):
            body = response()
            body['battleData']['leftTeam'][field] = value
            self.assert_bad(lambda: self.outcome(body))
        body = response()
        body['battleData']['leftTeam']['team'] = {}
        self.assert_bad(lambda: self.outcome(body))

    def test_target_team_read_uses_the_same_fingerprint_as_sparring_teams(self):
        body = response()
        outcome = self.outcome(body)
        for side, role_id in (('left', 42), ('right', 43)):
            source = body['battleData'][side + 'Team']
            view = parse_arena_combat_team({'teamInfo': source}, role_id=role_id)
            self.assertEqual(view['team'], outcome[side])
            self.assertEqual(view['fingerprint'], outcome[side + 'Fingerprint'])
        self.assert_bad(lambda: parse_arena_combat_team({'teamInfo': team(43)}, role_id=42))


if __name__ == '__main__':
    unittest.main()
