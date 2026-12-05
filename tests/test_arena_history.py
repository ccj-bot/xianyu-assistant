"""Historical eligibility uses the latest own result, not raw replay data."""
import unittest

from arena_history import latest_arena_results
from arena_state import ArenaDataError


def row(record_id, target=43, *, won=True, created=100):
    return {'id': record_id, 'roleId': 42, 'oppositeId': target,
            'isWin': won, 'isAttack': False, 'score': 10, 'created': created,
            'result': 'PRIVATE-REPLAY'}


def read(rows, **context):
    return latest_arena_results({'list': rows}, provider='wushuang',
        own_role_id=context.get('role', 42), own_server_id=1)


class ArenaHistoryTest(unittest.TestCase):
    def test_latest_timestamp_wins_even_when_response_order_differs(self):
        history = read([row(1), row(2, won=False, created=200)])
        self.assertIs(history['43']['isWin'], False)
        self.assertNotIn('PRIVATE', str(history))

    def test_no_extra_sample_requirement_or_twenty_record_display_cap(self):
        records = [row(i + 1, target=i + 100) for i in range(30)]
        history = read(records)
        self.assertEqual(len(history), 30)
        self.assertIs(history['129']['isWin'], True)

    def test_equal_timestamp_cannot_hide_a_loss_with_an_old_win(self):
        self.assertIs(read([row(1), row(2, won=False)])['43']['isWin'], False)
        self.assertIs(read([row(2, won=False), row(1)])['43']['isWin'], False)

    def test_missing_timestamp_preserves_newest_first_server_order(self):
        first, second = row(2, won=False), row(1)
        first.pop('created'); second.pop('created')
        self.assertIs(read([first, second])['43']['isWin'], False)

    def test_wrong_owner_invalid_results_and_duplicate_records_are_rejected(self):
        for rows in ([row(1), row(1)], [{**row(1), 'roleId': 99}],
                     [{**row(1), 'isWin': 1}], [{**row(1), 'created': True}]):
            with self.subTest(rows=rows), self.assertRaises(ArenaDataError):
                read(rows)
