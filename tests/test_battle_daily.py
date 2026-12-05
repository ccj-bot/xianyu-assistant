"""Offline fixtures from explicit frontend field contracts, no game accounts."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from battle_daily import (
    ARENA_FREE_STAT, BattleDataError, parse_arena_free, parse_arena_targets,
    parse_battle_result, parse_tower, probe_plan, tower_preflight, tower_stop_after,
)


def snapshot(stage=8, energy=7):
    return {'role': {'roleId': 42, 'battleTeam': {1: 101},
        'tower': {'id': stage, 'energy': energy, 'energyRecoveryTime': 1234, 'reward': {}},
        'statistics': {ARENA_FREE_STAT: 2}, 'statisticsTime': {ARENA_FREE_STAT: 1050}}}


def free_state(body, **overrides):
    args = {'provider': 'cs', 'max_free_num': 4,
            'now_s': 1100, 'day_start_s': 1000, 'day_end_s': 2000}
    return parse_arena_free(body, **{**args, **overrides})


class ProbePlanTest(unittest.TestCase):
    def test_read_probe_shapes_and_fresh_parameters(self):
        for provider in ('cs', 'wushuang'):
            plan = probe_plan(provider)
            self.assertEqual([(cmd, params) for cmd, _, params in plan], [
                ('tower_getinfo', {}), ('arena_getbattlerecord', {}),
                ('arena_getarearank', {'rankType': 2, 'minRank': 0, 'maxRank': 0}),
                ('team_getallteam', {}),
            ])
            self.assertFalse(any('start' in cmd or 'target' in cmd or 'buy' in cmd for cmd, _, _ in plan))
            plan[2][2]['rankType'] = 999
            self.assertEqual(probe_plan(provider)[2][2]['rankType'], 2)
        for provider in ('dream', 'unknown', '', None):
            with self.assertRaises(BattleDataError):
                probe_plan(provider)


class TowerParseTest(unittest.TestCase):
    def test_reward_boundary_uses_map_presence_and_not_the_value(self):
        body = snapshot(stage=10)
        before = deepcopy(body)
        for provider in ('cs', 'wushuang'):
            state = parse_tower(body, provider=provider)
            self.assertEqual(state.role_id, '42')
            self.assertEqual(state.pending_reward_id, 1)
            self.assertEqual((state.stage_id, state.energy, state.energy_recovery_time), (10, 7, 1234))
            self.assertEqual(tower_preflight(state, max_stage_id=30), 'tower_reward_pending')
        self.assertEqual(body, before)
        body['role']['tower']['reward'] = {'1': 0}
        state = parse_tower(body, provider='cs')
        self.assertIsNone(state.pending_reward_id)
        self.assertIsNone(tower_preflight(state, max_stage_id=30))
        self.assertIsNone(parse_tower(snapshot(stage=0), provider='cs').pending_reward_id)

    def test_missing_delta_fields_and_ambiguous_or_boolean_numbers_are_rejected(self):
        cases = []
        for field in ('id', 'energy', 'energyRecoveryTime', 'reward'):
            body = snapshot()
            del body['role']['tower'][field]
            cases.append(body)
        for field in ('id', 'energy', 'energyRecoveryTime'):
            body = snapshot()
            body['role']['tower'][field] = False
            cases.append(body)
        for rewards in ({1: 1, '1': 1}, {'01': 1}, {True: 1}, []):
            body = snapshot()
            body['role']['tower']['reward'] = rewards
            cases.append(body)
        body = snapshot()
        del body['role']['battleTeam']
        cases.append(body)
        for body in cases:
            with self.subTest(body=body), self.assertRaises(BattleDataError):
                parse_tower(body, provider='cs')

    def test_preflight_never_guesses_maximum_or_buys_energy_or_sets_a_team(self):
        state = parse_tower(snapshot(), provider='cs')
        self.assertEqual(tower_preflight(state), 'tower_config_missing')
        self.assertEqual(tower_preflight(state, max_stage_id=8), 'tower_max_stage')
        self.assertEqual(tower_preflight(replace(state, energy=0), max_stage_id=30), 'tower_energy_empty')
        self.assertEqual(tower_preflight(replace(state, has_battle_team=False), max_stage_id=30), 'tower_team_empty')
        for value in (True, 0, -1, '30'):
            with self.assertRaises(BattleDataError):
                tower_preflight(state, max_stage_id=value)

    def test_continue_requires_win_and_exactly_one_same_role_stage_advance(self):
        before = parse_tower(snapshot(stage=8), provider='cs')
        after = parse_tower(snapshot(stage=9, energy=8), provider='cs')
        # Energy may recover while a battle runs. Do not invent a fixed cost.
        win = parse_battle_result({'battleData': {'result': {'isWin': True, 'isTimeout': 0}}}, provider='cs')
        self.assertIsNone(tower_stop_after(before, after, win, max_stage_id=30))
        for after_state in (before, replace(after, stage_id=10)):
            self.assertEqual(tower_stop_after(before, after_state, win, max_stage_id=30), 'tower_progress_unconfirmed')
        for changed in (replace(after, role_id='43'), replace(after, provider='wushuang')):
            self.assertEqual(tower_stop_after(before, changed, win, max_stage_id=30), 'battle_identity_changed')
        self.assertEqual(tower_stop_after(before, after, replace(win, provider='wushuang'), max_stage_id=30), 'battle_identity_changed')
        self.assertEqual(tower_stop_after(before, after, replace(win, is_win=False), max_stage_id=30), 'battle_lost')
        self.assertEqual(tower_stop_after(before, after, replace(win, timed_out=True), max_stage_id=30), 'battle_timeout')
        boundary = replace(after, stage_id=10)
        self.assertEqual(tower_stop_after(after, boundary, win, max_stage_id=30), 'tower_reward_pending')


class ArenaFreeTest(unittest.TestCase):
    def test_counter_means_used_today_not_remaining(self):
        state = free_state(snapshot())
        self.assertEqual((state.used_today, state.free_remaining, state.counter_time), (2, 2, 1050))
        self.assertEqual(free_state(snapshot(), max_free_num=2).free_remaining, 0)
        self.assertEqual(free_state(snapshot(), max_free_num=0).free_remaining, 0)
        self.assertEqual(free_state(snapshot(), provider='wushuang').provider, 'wushuang')

    def test_previous_game_day_counter_resets_without_mutating_the_snapshot(self):
        body = snapshot()
        body['role']['statisticsTime'][ARENA_FREE_STAT] = 999
        original = deepcopy(body)
        state = free_state(body)
        self.assertEqual((state.used_today, state.free_remaining), (0, 4))
        self.assertEqual(body, original)
        body['role']['statisticsTime'][ARENA_FREE_STAT] = 1000
        self.assertEqual(free_state(body).used_today, 2)

    def test_absent_entries_follow_client_zero_but_absent_maps_are_incomplete(self):
        body = snapshot()
        body['role']['statistics'] = {}
        body['role']['statisticsTime'] = {}
        self.assertEqual(free_state(body).free_remaining, 4)
        for field in ('statistics', 'statisticsTime'):
            incomplete = snapshot()
            del incomplete['role'][field]
            with self.assertRaises(BattleDataError):
                free_state(incomplete)

    def test_limit_clock_and_future_timestamps_cannot_silently_allow_a_paid_fight(self):
        for override in ({'max_free_num': None}, {'max_free_num': True},
                         {'day_start_s': 1200}, {'day_end_s': 1100},
                         {'now_s': False}, {'now_s': '1100'}):
            with self.subTest(override=override), self.assertRaises(BattleDataError):
                free_state(snapshot(), **override)
        for field, value in [('statistics', False), ('statistics', -1),
                             ('statisticsTime', 1101), ('statisticsTime', True)]:
            body = snapshot()
            body['role'][field][ARENA_FREE_STAT] = value
            with self.subTest(field=field, value=value), self.assertRaises(BattleDataError):
                free_state(body)


class ResultAndTargetTest(unittest.TestCase):
    def test_only_authoritative_nested_boolean_result_is_a_known_outcome(self):
        for provider in ('cs', 'wushuang'):
            outcome = parse_battle_result({'battleData': {'result': {'isWin': False, 'isTimeout': 0}}}, provider=provider)
            self.assertIs(outcome.is_win, False)
            self.assertIs(outcome.timed_out, False)
        self.assertIsNone(parse_battle_result({'battleData': {'result': {'isWin': True}}}, provider='cs').timed_out)
        invalid = [{'isWin': True}, {'result': {'isWin': True}}, {'battleData': {'isWin': True}},
                   *({'battleData': {'result': {'isWin': x}}} for x in (None, 0, 1, 'false', 'true')),
                   {'battleData': {'result': {'isWin': True, 'isTimeout': 2}}}]
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(BattleDataError):
                parse_battle_result(body, provider='cs')

    def test_targets_keep_available_fields_and_never_select_or_refresh(self):
        body = {'roleList': [{'roleId': 43, 'info': {'name': '静态样例', 'power': 100}, 'score': 12.5},
                             {'roleId': '44', 'info': {}}]}
        original = deepcopy(body)
        result = parse_arena_targets(body, provider='cs', own_role_id='42')
        self.assertIsInstance(result, tuple)
        self.assertEqual((result[0].role_id, result[0].name, result[0].power, result[0].score),
                         ('43', '静态样例', 100, 12.5))
        self.assertEqual((result[1].name, result[1].power, result[1].score), (None, None, None))
        self.assertEqual(body, original)
        self.assertEqual(parse_arena_targets({'roleList': []}, provider='wushuang', own_role_id=42), ())

    def test_self_duplicate_and_malformed_targets_are_rejected(self):
        invalid = [None, {}, {'roleList': {}},
                   {'roleList': [{'roleId': 42, 'info': {}}]},
                   {'roleList': [{'roleId': 43, 'info': {}}, {'roleId': '43', 'info': {}}]},
                   {'roleList': [{'roleId': False, 'info': {}}]},
                   {'roleList': [{'roleId': 43}]},
                   {'roleList': [{'roleId': 43, 'info': {'power': float('nan')}}]}]
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(BattleDataError):
                parse_arena_targets(body, provider='cs', own_role_id=42)

    def test_target_identity_name_and_list_size_are_bounded(self):
        invalid = [
            {'roleList': [{'roleId': 2 ** 64, 'info': {}}]},
            {'roleList': [{'roleId': str(2 ** 64), 'info': {}}]},
            {'roleList': [{'roleId': 43, 'info': {'name': '长' * 81}}]},
            {'roleList': [{'roleId': number, 'info': {}} for number in range(100, 201)]},
        ]
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(BattleDataError):
                parse_arena_targets(body, provider='cs', own_role_id=42)

    def test_dream_never_inherits_a_same_named_provider_contract(self):
        for call in (
            lambda: parse_tower(snapshot(), provider='dream'),
            lambda: free_state(snapshot(), provider='dream'),
            lambda: parse_battle_result({'battleData': {'result': {'isWin': True}}}, provider='dream'),
            lambda: parse_arena_targets({'roleList': []}, provider='dream', own_role_id=42),
        ):
            with self.assertRaises(BattleDataError) as caught:
                call()
            self.assertEqual(caught.exception.kind, 'unsupported_provider')


if __name__ == '__main__':
    unittest.main()
