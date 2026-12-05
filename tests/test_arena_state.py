"""Synthetic fixtures from the separately audited native CS and WS schemas."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arena_state import ArenaDataError, parse_arena_rank, parse_arena_records, parse_arena_team


def rank():
    return {'myRank': {'roleId': 42, 'serverId': 1, 'rank': 5, 'score': 123.75,
                       'name': 'PRIVATE-UNUSED', 'roleToken': 'PRIVATE-TOKEN'},
            'list': [{'roleId': 999, 'rank': 1}], 'lastLevelRank': {'rank': 1}}


def record(record_id=1):
    return {'id': record_id, 'roleId': 42, 'oppositeId': 43,
            'oppositeName': '对手', 'isWin': True, 'isAttack': False,
            'score': 10.5, 'result': 'PRIVATE-REPLAY', 'oppositeHead': 'PRIVATE-IMAGE'}


class ArenaStateTest(unittest.TestCase):
    def rank_read(self, body, provider='cs', **kwargs):
        return parse_arena_rank(body, provider=provider, own_role_id=42, own_server_id=1, **kwargs)

    def records_read(self, rows, provider='cs'):
        return parse_arena_records({'list': rows}, provider=provider, own_role_id=42, own_server_id=1)

    def test_my_rank_only_binds_role_and_server_and_mirrors_floor(self):
        for provider in ('cs', 'wushuang'):
            body = rank(); original = deepcopy(body)
            value = self.rank_read(body, provider)
            self.assertEqual(value, {'status': 'known', 'roleId': '42', 'serverId': '1',
                                     'rank': 5, 'score': 123})
            self.assertEqual(body, original)
            self.assertNotIn('PRIVATE', str(value))

    def test_missing_field_is_unknown_not_constructor_zero_or_other_rank(self):
        body = rank(); del body['myRank']['score']
        value = self.rank_read(body)
        self.assertEqual((value['status'], value['rank'], value['score']), ('partial', 5, None))
        for body in ({'list': [{'rank': 1}]}, {'myRank': {}}, {'myRank': None}):
            with self.subTest(body=body), self.assertRaises(ArenaDataError):
                self.rank_read(body)

    def test_wrong_identity_missing_server_and_bad_numbers_fail_closed(self):
        for field, value in (('roleId', 99), ('serverId', 2), ('rank', True),
                             ('rank', -1), ('score', float('nan')), ('score', '12'),
                             ('score', 10 ** 1000), ('roleId', 10 ** 1000)):
            body = rank(); body['myRank'][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ArenaDataError):
                self.rank_read(body)
        with self.assertRaises(ArenaDataError):
            parse_arena_rank(rank(), provider='cs', own_role_id=42, own_server_id=None)

    def test_record_fields_are_whitelisted_and_result_is_never_retained(self):
        for provider in ('cs', 'wushuang'):
            rows = [record()]; original = deepcopy(rows)
            value = self.records_read(rows, provider)
            self.assertEqual(value['records'], [{'id': '1', 'opponentRoleId': '43',
                'opponentName': '对手', 'isWin': True, 'isAttack': False, 'score': 10.5}])
            self.assertNotIn('PRIVATE', str(value))
            self.assertEqual(rows, original)
        self.assertEqual(self.records_read([])['records'], [])

    def test_record_bounds_duplicates_and_identity_are_checked(self):
        for field, value in (('roleId', 99), ('oppositeId', 42), ('isWin', 1),
                             ('isAttack', 0), ('score', float('inf')),
                             ('score', 10 ** 1000), ('id', 2 ** 64), ('id', str(2 ** 64)),
                             ('oppositeName', '长' * 81), ('id', 0)):
            row = record(); row[field] = value
            with self.subTest(field=field), self.assertRaises(ArenaDataError):
                self.records_read([row])
        with self.assertRaises(ArenaDataError): self.records_read([record(), record()])
        with self.assertRaises(ArenaDataError): self.records_read([record(i + 1) for i in range(101)])
        value = self.records_read([record(i + 1) for i in range(21)])
        self.assertEqual((len(value['records']), value['total'], value['truncated']), (20, 21, True))

    def test_record_score_is_preserved_without_guessing_signed_delta(self):
        row = record(); row.update(score=-10.5, isWin=False)
        self.assertEqual(self.records_read([row])['records'][0]['score'], -10.5)
        row['id'] = 2 ** 64 - 1
        self.assertEqual(self.records_read([row])['records'][0]['id'], str(2 ** 64 - 1))

    def test_dream_and_dianfeng_never_inherit_the_contract(self):
        for provider in ('dream', 'dianfeng', 'unknown', None):
            for parser, body in ((parse_arena_rank, rank()), (parse_arena_records, {'list': []})):
                with self.subTest(provider=provider, parser=parser), self.assertRaises(ArenaDataError):
                    parser(body, provider=provider, own_role_id=42, own_server_id=1)

    def test_team_reads_dedicated_power_and_reports_unknown_week_validity(self):
        body = {'roleTeam': {'roleId': 42, 'powerInfo': {'1': 789.5},
            'battleTeamInfo': {'1': {'0': {'heroId': 101}}},
            'updateTimeInfo': {'1': 1234}, 'secret': 'PRIVATE'},
            'role': {'power': 99999999}}
        for provider in ('cs', 'wushuang'):
            value = parse_arena_team(body, provider=provider, own_role_id=42, own_server_id=1)
            self.assertEqual(value['power'], 789.5)
            self.assertEqual(value['updatedAt'], 1234)
            self.assertTrue(value['hasTeam'])
            self.assertEqual(value['weekValidity'], 'unverified')
            self.assertNotIn('PRIVATE', str(value))

    def test_team_missing_or_ambiguous_power_never_falls_back_to_role_power(self):
        for power in (None, {}, {'1': True}, {'1': -1}, {'1': 10 ** 1000},
                      {1: 9, '1': 10}, {True: 12}):
            body = {'roleTeam': {'roleId': 42, 'powerInfo': power}, 'role': {'power': 999}}
            with self.subTest(power=power), self.assertRaises(ArenaDataError):
                parse_arena_team(body, provider='cs', own_role_id=42, own_server_id=1)
        with self.assertRaises(ArenaDataError):
            parse_arena_team({'roleTeam': {'roleId': 99, 'powerInfo': {'1': 10}}},
                             provider='cs', own_role_id=42, own_server_id=1)

    def test_team_membership_never_uses_truthiness_of_unknown_slot_values(self):
        for slots, expected in (({}, False), ({'0': {'heroId': 101}}, True),
                                ({'0': 0}, None), ({'0': False}, None),
                                ({'0': {'heroId': 0}}, None), ({'bad': {'heroId': 101}}, None)):
            body = {'roleTeam': {'roleId': 42, 'powerInfo': {'1': 10},
                                 'battleTeamInfo': {'1': slots}}}
            value = parse_arena_team(body, provider='cs', own_role_id=42, own_server_id=1)
            self.assertEqual(value['status'], 'known')
            self.assertIs(value['hasTeam'], expected)


if __name__ == '__main__':
    unittest.main()
