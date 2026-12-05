"""Offline checks of the current ten-sparring arena rules."""
import datetime as dt
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arena_policy import (ArenaPolicy, SparringCandidate, arena_stop_reason,
                          choose_sparring_target, evaluate_sparring,
                          normalize_arena_policy)
from battle_daily import ArenaTarget


def candidate(role_id, wins, *, power=None, batch='current'):
    return SparringCandidate(ArenaTarget(str(role_id), None, power, None), batch,
                              (True,) * wins + (False,) * (10 - wins))


def beijing_ms(hour, minute=0, second=0, microsecond=0):
    stamp = dt.datetime(2026, 10, 25, hour, minute, second, microsecond,
                        tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return int(stamp.timestamp() * 1000)


class ArenaPolicyTests(unittest.TestCase):
    def test_only_goal_is_required_and_legacy_fields_are_rejected(self):
        self.assertEqual(normalize_arena_policy({'targetRank': 10}), ArenaPolicy(10))
        self.assertIsNone(normalize_arena_policy({'targetRank': 10}).max_battles)
        self.assertIsNone(normalize_arena_policy({'targetRank': 10}).max_candidates)
        self.assertEqual(normalize_arena_policy({'targetRank': 1, 'maxBattles': 2,
                                                'maxCandidates': 3}), ArenaPolicy(1, 2, 3))
        for key in ('maxTickets', 'maxOpponentPowerPercent', 'maxLosses', 'other'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                normalize_arena_policy({'targetRank': 10, key: 1})

    def test_policy_values_are_strict_and_bounded(self):
        for raw in (None, [], {}, {'maxBattles': 10}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize_arena_policy(raw)
        for key in ('targetRank', 'maxBattles', 'maxCandidates'):
            for invalid in (True, False, '1', 1.0, -1, 0, 1000001) + ((None,) if key == 'targetRank' else ()):
                with self.subTest(key=key, invalid=invalid), self.assertRaises(ValueError):
                    normalize_arena_policy({'targetRank': 10, key: invalid})

    def test_exact_ten_bool_trials_need_at_least_six_wins(self):
        for wins, qualified in ((5, False), (6, True), (7, True), (10, True)):
            with self.subTest(wins=wins):
                summary = evaluate_sparring([True] * wins + [False] * (10 - wins))
                self.assertTrue(summary.complete)
                self.assertEqual(summary.wins, wins)
                self.assertEqual(summary.losses, 10 - wins)
                self.assertEqual(summary.unknown, 0)
                self.assertIs(summary.qualified, qualified)

    def test_incomplete_extra_or_unknown_results_never_qualify(self):
        for results in ([True] * 6, [True] * 9, [True] * 11,
                        [True] * 9 + [None], [True] * 9 + [1],
                        [True] * 9 + ['draw'], [True] * 9 + [{'isWin': True}],
                        None, 'TTTTTTTTTT'):
            with self.subTest(results=results):
                summary = evaluate_sparring(results)
                self.assertFalse(summary.complete)
                self.assertIsNone(summary.qualified)

    def test_same_batch_and_completed_trials_are_required(self):
        stale = candidate(2, 10, batch='old')
        low = candidate(3, 5)
        incomplete = SparringCandidate(ArenaTarget('4', None, 1, None), 'current', (True,) * 6)
        qualified = candidate(5, 6)
        selected = choose_sparring_target((stale, low, incomplete, qualified),
                                          batch_id='current', own_role_id=1)
        self.assertIs(selected, qualified)
        self.assertIsNone(choose_sparring_target((stale, low, incomplete),
                                                batch_id='current', own_role_id=1))

    def test_more_wins_beat_lower_power_and_no_power_threshold_is_applied(self):
        weaker = candidate(2, 6, power=1)
        stronger = candidate(3, 7, power=10 ** 400)
        self.assertIs(choose_sparring_target((weaker, stronger), batch_id='current',
                                             own_role_id=1), stronger)

    def test_ties_use_exact_known_power_then_numeric_identity(self):
        rows = (candidate(10, 6, power=2 ** 100 + 1), candidate(2, 6, power=2 ** 100),
                candidate(3, 6, power=float('nan')))
        for candidates in (rows, tuple(reversed(rows))):
            self.assertEqual(choose_sparring_target(candidates, batch_id='current',
                                                    own_role_id=1).target.role_id, '2')
        tied = (candidate(10, 6, power=50), candidate(2, 6, power=50))
        self.assertEqual(choose_sparring_target(tied, batch_id='current', own_role_id=1).target.role_id, '2')

    def test_unknown_power_does_not_override_sparring_and_exclusions_work(self):
        own, excluded, valid = candidate(1, 10), candidate(2, 9), candidate(3, 6)
        self.assertIs(choose_sparring_target((own, excluded, valid), batch_id='current',
                                             own_role_id=1, excluded_role_ids=('2',)), valid)
        for power in (None, True, 'unknown', 0, -1, float('inf')):
            row = candidate(3, 6, power=power)
            self.assertIs(choose_sparring_target((row,), batch_id='current', own_role_id=1), row)

    def state(self):
        return {'rank': 11, 'tickets_remaining': 11, 'server_time_ms': beijing_ms(12),
                'battles': 0, 'policy': ArenaPolicy(10)}

    def test_goal_and_unknown_rank_are_distinct(self):
        state = self.state()
        self.assertIsNone(arena_stop_reason(**state))
        self.assertEqual(arena_stop_reason(**dict(state, rank=10)), 'arena_target_reached')
        self.assertIsNone(arena_stop_reason(**dict(state, rank=0)))
        self.assertIsNone(arena_stop_reason(**dict(state, rank=0, policy=ArenaPolicy(100))))
        for rank in (-1, True, '1', 1.0, None):
            with self.subTest(rank=rank):
                self.assertEqual(arena_stop_reason(**dict(state, rank=rank)), 'arena_rank_unknown')

    def test_ticket_reserve_is_current_inventory_not_a_run_budget(self):
        state = self.state()
        for tickets in (0, 1, 9, 10):
            self.assertEqual(arena_stop_reason(**dict(state, tickets_remaining=tickets)),
                             'arena_ticket_reserve')
        self.assertIsNone(arena_stop_reason(**dict(state, tickets_remaining=11)))
        self.assertIsNone(arena_stop_reason(**dict(state, tickets_remaining=10 ** 100)))
        for tickets in (None, True, '11', 11.0, -1):
            self.assertEqual(arena_stop_reason(**dict(state, tickets_remaining=tickets)),
                             'arena_tickets_unknown')

    def test_beijing_operating_window_uses_server_epoch_boundaries(self):
        state = self.state()
        for stamp, allowed in ((beijing_ms(5, 59, 59, 999000), False),
                               (beijing_ms(6), True),
                               (beijing_ms(21, 59, 59, 999000), True),
                               (beijing_ms(22), False), (beijing_ms(0), False)):
            with self.subTest(stamp=stamp):
                self.assertEqual(arena_stop_reason(**dict(state, server_time_ms=stamp)),
                                 None if allowed else 'arena_outside_hours')

    def test_unknown_clock_or_technical_limit_stops_without_host_clock(self):
        state = self.state()
        for stamp in (None, True, '123', 1.5, 0, -1, 10 ** 100):
            self.assertEqual(arena_stop_reason(**dict(state, server_time_ms=stamp)),
                             'arena_clock_unknown')
        self.assertIsNone(arena_stop_reason(**dict(state, battles=100)))
        self.assertIsNone(arena_stop_reason(**dict(state, battles=100000)))
        self.assertEqual(arena_stop_reason(**dict(state, battles=100, policy=ArenaPolicy(10,100))), 'arena_battle_limit')
        for battles in (None, True, '1', 1.0, -1):
            self.assertEqual(arena_stop_reason(**dict(state, battles=battles)), 'arena_state_unknown')


if __name__ == '__main__':
    unittest.main()
