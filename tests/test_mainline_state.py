"""Mainline progress and server result semantics, without transport."""
from dataclasses import replace
import unittest

from game_client import GameError
from mainline_state import (MainlineResult, mainline_transition, parse_mainline_result,
                            parse_mainline_state, parse_mainline_time)


def role(level=8001, chapter=81):
    return {'role': {'roleId': 42, 'serverId': 1, 'levelId': level,
                     'chapter': chapter, 'level': 9000, 'tower': {'id': 9999}}}


def state(body=None, provider='cs'):
    return parse_mainline_state(role() if body is None else body, provider=provider,
                                own_role_id='42', own_server_id=1)


class MainlineStateTest(unittest.TestCase):
    def test_completed_8000_uses_current_8001_and_stays_separate_from_tower(self):
        for provider in ('cs', 'wushuang', 'dream'):
            value = state(provider=provider)
            self.assertEqual(value.current_level_id, 8001)
            self.assertEqual(value.completed_levels, 8000)
            self.assertEqual(value.chapter, 81)
        self.assertEqual(state(role(1, 0)).completed_levels, 0)
        self.assertEqual(state(role(8000)).completed_levels, 7999)

    def test_mainline_fields_are_required_without_level_or_tower_fallback(self):
        for field in ('levelId', 'chapter'):
            body = role()
            del body['role'][field]
            with self.subTest(field=field), self.assertRaises(GameError):
                state(body)
        for value in (True, False, None, -1, '8001', 8001.0, 2 ** 200):
            with self.subTest(value=value), self.assertRaises(GameError):
                state(role(value))

    def test_role_and_server_are_bound_and_provider_is_explicit(self):
        for field, value in (('roleId', 99), ('serverId', 2), ('roleId', True), ('serverId', None)):
            body = role()
            body['role'][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(GameError):
                state(body)
        with self.assertRaises(GameError):
            state(provider='dianfeng')

    def test_calculated_wait_binds_level_and_has_strict_finite_seconds(self):
        for seconds in (1, 1.25, 86400):
            self.assertEqual(parse_mainline_time({'currLevel': 8001, 'battleTime': seconds},
                             current_level_id=8001), seconds)
        for seconds in (None, True, 0, -1, '1', float('nan'), float('inf'), 86401, 2 ** 200):
            with self.subTest(seconds=seconds), self.assertRaises(GameError):
                parse_mainline_time({'currLevel': 8001, 'battleTime': seconds}, current_level_id=8001)
        for body in ({'currLevel': 8000, 'battleTime': 1}, {'battleTime': 1},
                     {'currLevel': True, 'battleTime': 1}, {'currLevel': 8001}):
            with self.subTest(body=body), self.assertRaises(GameError):
                parse_mainline_time(body, current_level_id=8001)

    def test_results_require_explicit_bool_level_and_next_time(self):
        value = parse_mainline_result({'success': True, 'currLevel': 8002, 'nextTime': 1})
        self.assertTrue(value.success)
        for field, values in (('success', (1, 'true', None)), ('currLevel', (True, '8002', 0)),
                              ('nextTime', (True, None, float('nan'), '1', 2 ** 200))):
            for invalid in values:
                body = {'success': True, 'currLevel': 8002, 'nextTime': 1}
                body[field] = invalid
                with self.subTest(field=field, invalid=invalid), self.assertRaises(GameError):
                    parse_mainline_result(body)
        with self.assertRaises(GameError):
            parse_mainline_result({'isWin': True, 'currLevel': 8002, 'nextTime': 1})

    def test_only_exact_server_and_fresh_role_progress_counts_as_victory(self):
        before = state()
        after = state(role(8002))
        receipt = MainlineResult(True, 8002, 1)
        self.assertIsNone(mainline_transition(before, after, receipt))
        cases = (
            (before, MainlineResult(True, 8001, 1), 'mainline_no_progress'),
            (state(role(8000)), MainlineResult(True, 8000, 1), 'mainline_rollback'),
            (state(role(8002, 80)), receipt, 'mainline_rollback'),
            (after, MainlineResult(True, 8003, 1), 'mainline_progress_unconfirmed'),
            (state(role(8003)), MainlineResult(True, 8003, 1), 'mainline_progress_unconfirmed'),
            (before, MainlineResult(False, 8001, 1), 'mainline_lost'),
            (after, MainlineResult(False, 8002, 1), 'mainline_progress_unconfirmed'),
            (before, MainlineResult(False, 8001, -1), 'mainline_timeout'),
            (replace(after, role_id='99'), receipt, 'role_shape'),
        )
        for current, result, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(mainline_transition(before, current, result), reason)


if __name__ == '__main__':
    unittest.main()
